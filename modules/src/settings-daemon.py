# Per-user settings daemon for agent-box (issue #36).
# (Run via pkgs.writers.writePython3Bin, which supplies the interpreter
# shebang; no #! line here so it stays lint-clean.)
#
# Runs AS THE AGENT USER (no root) — it only ever touches files the user
# already owns and only kills the user's own tmux session, so it crosses no
# privilege boundary. One instance per web-terminal user, bound to
# 127.0.0.1:<port>; Caddy reverse-proxies https://<domain>/<user>/settings*
# to it INSIDE that user's existing basic-auth block, so there is no new
# auth surface (see modules/agent-box.nix).
#
# Purpose: let the end user add/remove agent secrets (GH_TOKEN,
# ANTHROPIC_API_KEY, ...) WITHOUT a nixos-rebuild and WITHOUT ever typing the
# secret into the agent chat/terminal (which would leak into the transcript,
# tmux scrollback, and model context). The secret path is
# browser -> TLS (Caddy) -> this daemon -> ~/.config/agent-box/env (0600).
#
# The UI lists key NAMES only; it never renders a stored value. "Apply"
# kills the user's tmux sessions (same uid, via the PrivateTmp socket
# under TMUX_TMPDIR); the supervisor in the agent unit brings them
# back with the fresh environment.
#
# Sessions (issue 59): the daemon is also the web CRUD surface for the
# user-owned sessions.json — add/delete/restart sessions, managed on
# every user's settings page. For the primary web user
# (AGENT_BOX_HOME=1) the vhost root (/) additionally serves a tabbed
# terminal workspace (issue 119): one tab per session, each pane an
# iframe onto the per-session ttyd URL. The reconcile/respawn
# logic deliberately does NOT live here (a daemon crash or restart
# must never take the agent sessions down): the daemon only writes the
# file and kills the user's own tmux sessions; the supervisor in the
# hardened agent unit does the starting.
#
# Deliberately Python-3-stdlib only: no third-party imports, so it stays
# tiny and auditable and needs nothing beyond pkgs.python3.
#
# Listening (issue #49): under the module, systemd socket-activates the
# daemon on a pre-bound unix socket (0660 <user>:caddy — only the user and
# the caddy reverse-proxy can connect; localhost TCP was reachable by every
# local user). Without LISTEN_FDS (dev rigs, e2e runs) it falls back to
# binding 127.0.0.1:$AGENT_BOX_SETTINGS_PORT itself.
#
# Configuration comes from the environment (set by the systemd unit):
#   AGENT_BOX_SETTINGS_USER      the linux user name (display only)
#   AGENT_BOX_SETTINGS_ENV_FILE  path to the env file to manage
#   AGENT_BOX_SETTINGS_BASE      URL base path, e.g. /alice/settings
#   AGENT_BOX_DOWNLOADS_DIR      the file drop served at /<user>/downloads/
#                                 (empty = no drop, so the route 404s)
#   AGENT_BOX_UPLOADS_DIR        destination for temporary-link uploads
#   AGENT_BOX_RECEIVE_STATE_DIR  capability records and partial-file state
#   AGENT_BOX_SETTINGS_PORT      dev fallback TCP port on 127.0.0.1
#                                 (ignored when socket-activated)
#   AGENT_BOX_TMUX_SOCKET        tmux -L socket name (e.g. agent-box)
#   AGENT_BOX_TMUX_TMPDIR        TMUX_TMPDIR the agent's socket lives under
#   AGENT_BOX_TMUX_BIN           absolute path to the tmux binary
#   AGENT_BOX_SESSIONS_FILE      path to the user's sessions.json
#   AGENT_BOX_HOME               "1" = also serve the tabbed terminal
#                                 workspace at / (primary web user)
#   AGENT_BOX_AGENTS             comma-separated installed agent CLIs
#   AGENT_BOX_PASSWORD_CMD       no-argument sudo command that verifies
#                                 and replaces this user's web password
#   AGENT_BOX_WEBHOOK_SCRIPT     pinned local-webhook webhook.py (empty =
#                                 no webhook receiver, so no panel — but
#                                 the page still says which of "off" and
#                                 "misconfigured" it is)
#   AGENT_BOX_WEBHOOK_STATE_DIR  where its filter.*.json files live
#   AGENT_BOX_WEBHOOK_URL        the receiver endpoint senders POST to
#   AGENT_BOX_WEBHOOK_PYTHON     interpreter for that script
#   AGENT_BOX_CONNECT_BINS       "<id>=<binary>" pairs for the guided
#                                 sign-in cards (claude, codex, github)
#   AGENT_BOX_PORTAL_ISSUER      portal handover (issue #541): the `iss`
#                                 a handover token must carry
#   AGENT_BOX_PORTAL_REDIRECT_URL  optional return link for the 401 page
#                                 (defaults to the issuer's origin)
#   AGENT_BOX_PORTAL_JWKS_URL    where the portal publishes its signing
#                                 keys; defaults to the issuer's
#                                 /.well-known/jwks.json
#   AGENT_BOX_PORTAL_USER        the portal user id this linux user is
#                                 provisioned for. A completed portalUser
#                                 transfer (issue #774) overrides this at
#                                 runtime from WEB_SESSION_DIR/identity/,
#                                 without needing this variable, or the
#                                 unit's environment, to change at all.
#   AGENT_BOX_PORTAL_PROJECT     the portal project id this linux user is
#   AGENT_BOX_WEB_SESSION_DIR    where minted sessions and spent token
#                                 ids live (default: beside the env file)
#   AGENT_BOX_OPENSSL            openssl to verify signatures with
#                                 All six empty = no handover route at all.

import base64
import colorsys
import concurrent.futures
import contextlib
import email.utils
import errno
import fcntl
import functools
import glob
import hashlib
import hmac
import html
import http.server
import ipaddress
import json
import mimetypes
import os
import pwd
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zlib

# The env store's format lives in ONE place (issue #212): src/lib/envstore.py,
# which the generated module prepends to this file (see settingsDaemon in
# modules/agent-box.nix.in, the same seam envExecWrapper and envStoreCli use).
# This daemon is the file's main writer and does NOT shell out to the CLI: a
# secret must not travel through the argv of a helper process to get written.
# The names that library defines — KEY_RE, ENV_HEADER, PROFILE_RESERVED,
# as_dict/load/keys/update/profile_header — are therefore already bound here
# and are used below. PROFILE_RESERVED in particular is NOT redefined here:
# env-exec skips exactly those keys when it exports a profile's environment
# at spawn, so a second copy could classify a key as environment that the
# spawn path then refuses to export, and the profile's value would silently
# never reach the session.

USER = os.environ.get("AGENT_BOX_SETTINGS_USER", "agent")
ENV_FILE = os.environ["AGENT_BOX_SETTINGS_ENV_FILE"]
# Agent profiles (issue #321) live beside the env store, one file per profile.
# The preamble cache key reads this too: a watch's launch report names the
# profile AGENT_BOX_HOOK_PROFILE picks and whether it still exists, so
# creating or deleting a profile changes that report without touching the env
# file.
PROFILES_DIR = os.path.join(os.path.dirname(ENV_FILE), "profiles")
# The profile CLI, pinned by the unit (step 5 of #321). The page reads and
# writes profile FILES itself, with the same parser as the env store — but it
# never maps a profile onto harness arguments, because that mapping lives in
# exactly one place, `agent-box-profile launch` (#337). A second copy here
# would drift, and then what this page shows and what a session gets would
# disagree. Empty on a box whose unit predates this: the editor still works,
# only the resolved launch line and its warnings go missing.
PROFILE_BIN = os.environ.get("AGENT_BOX_PROFILE_BIN", "")
# Secret broker (issue #922). A profile carries two DIFFERENT kinds of value,
# and this page keeps them apart: harness environment (the profile file; the
# assistant starts with it, so an API key or an endpoint URL goes here) and
# broker secrets (never in the assistant's environment; only a tool call
# `exec_with_secrets` can inject one, into one command). The daemon is stdlib
# only and the broker client needs `cryptography`, so it calls the pinned CLI
# and sends a value on its stdin - never in argv. Both are empty when the box
# has no broker, and the page then shows no secrets half at all.
SECRET_BIN = os.environ.get("AGENT_BOX_SECRET_BIN", "")
SECRET_SOCKET = os.environ.get("AGENT_BOX_SECRET_SOCKET", "")
OIDC_APPROVAL_FIELDS = ("id", "credentialId", "authenticator_data", "client_data_json",
                        "signature")


def oidc_call(message):
    """One round trip to this user's secret broker for the cloud-access tap
    (the broker verifies the assertion itself; this daemon only relays it, so
    it can deny or delay an approval but never grant one). None when the
    broker cannot be reached."""
    if not SECRET_SOCKET:
        return None
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(10)
            conn.connect(SECRET_SOCKET)
            conn.sendall(struct.pack(">I", len(body)) + body)
            head = b""
            while len(head) < 4:
                chunk = conn.recv(4 - len(head))
                if not chunk:
                    return None
                head += chunk
            (size,) = struct.unpack(">I", head)
            if size > 1 << 20:
                return None
            data = b""
            while len(data) < size:
                chunk = conn.recv(min(65536, size - len(data)))
                if not chunk:
                    return None
                data += chunk
        reply = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return reply if isinstance(reply, dict) else None
# Same charset and length the CLI's valid_name() enforces (profile-cli.sh):
# one file per profile, so the name is also a path component.
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
PROFILE_RESERVED_LABELS = {
    "HARNESS": "Assistant",
    "MODEL": "Model",
    "EFFORT": "Reasoning level",
    "SYSTEM_PROMPT": "Instructions",
}
# PROFILE_RESERVED (the launch config) comes from the env store above, which
# is also what env-exec skips at spawn. Every OTHER key in a profile is
# session environment, and is listed by NAME only — a profile is exactly
# where a token ends up.
BASE = os.environ.get("AGENT_BOX_SETTINGS_BASE", "/settings").rstrip("/")
PORT = int(os.environ.get("AGENT_BOX_SETTINGS_PORT", "8080"))
TMUX_SOCKET = os.environ.get("AGENT_BOX_TMUX_SOCKET", "agent-box")
TMUX_TMPDIR = os.environ.get("AGENT_BOX_TMUX_TMPDIR", "")
TMUX_BIN = os.environ.get("AGENT_BOX_TMUX_BIN", "tmux")
# Sessions (issue 59): the daemon is the web CRUD surface for the
# user-owned sessions.json; the supervisor inside the agent unit
# reconciles tmux against it (starts within ~2s). The daemon only
# ever writes the file and kills the user's own tmux sessions.
SESSIONS_FILE = os.environ.get("AGENT_BOX_SESSIONS_FILE", "")
# Primary web user's daemon (Caddy proxies the vhost root here, behind
# the same cookie-or-basic auth as the terminal): GET / renders the
# tabbed terminal workspace and session CRUD lives at /sessions/*.
# The settings page keeps the session manager list plus secrets +
# danger zone.
HOME = os.environ.get("AGENT_BOX_HOME", "") == "1"
# This user's own space on the vhost: the workspace page at TERM_HOME, the
# settings page under it, and one path per session. The
# vhost root is a user picker that lands here — so a bookmark of the
# handed-out URL opens the box, not a single raw terminal.
TERM_BASE = "/" + urllib.parse.quote(
    os.environ.get("AGENT_BOX_SETTINGS_USER", "agent"), safe="")
TERM_HOME = TERM_BASE + "/"
# Every terminal user on this box, in the order the vhost lists them, so
# the root picker can name them. One entry (the norm) means there is
# nothing to pick and the root redirects straight into it.
WEB_USERS = [x for x in os.environ.get("AGENT_BOX_WEB_USERS", "").split(",") if x]
# Where session CRUD routes live, and the page they redirect back to.
SESS_BASE = "" if HOME else BASE
SESS_PAGE = TERM_HOME if HOME else BASE + "/"
AGENTS = [a for a in os.environ.get("AGENT_BOX_AGENTS", "claude").split(",") if a]
# Full sudo command line that triggers the box update (issue 54). Empty
# when selfUpdate is off, which hides the Update card and 404s the route.
UPDATE_CMD = os.environ.get("AGENT_BOX_UPDATE_CMD", "")
# Running agent-box git rev + GitHub owner/repo (set alongside
# UPDATE_CMD when selfUpdate is on) — shown on the Update card and
# used by its non-blocking GitHub update check.
REPO = os.environ.get("AGENT_BOX_REPO", "")
REV = os.environ.get("AGENT_BOX_REV", "")
# What the chat app compares to notice a newer box. Boxes without self-update
# have no REV, so fall back to an id of this process: the daemon restarts when
# the box is updated, which is exactly when the app should reload.
CHAT_REV = REV or secrets.token_hex(8)
# Read-only handles for the {BASE}/status progress endpoint the page
# polls after triggering an update: the update oneshot's unit name and
# a systemctl binary to `show` its state with. Both empty unless
# selfUpdate is on (no unit to watch) or on dev rigs without systemd;
# the endpoint then simply omits the update block. Querying unit state
# is unprivileged — no sudo, unlike the trigger in UPDATE_CMD.
UPDATE_UNIT = os.environ.get("AGENT_BOX_UPDATE_UNIT", "")
SYSTEMCTL = os.environ.get("AGENT_BOX_SYSTEMCTL", "")
# Read-only ~/sites/*.caddy previews and systemd --user services panel
# (issue #1131, Part 1). Derived from $HOME (always set by systemd for
# User=%i; empty in hermetic tests that clear HOME).
SITES_DIR = (
    os.path.join(os.environ["HOME"], "sites")
    if os.environ.get("HOME") else ""
)
SITES_SNIPPET_MAX_BYTES = 65536
USER_SERVICES_LIMIT = 50
UINT64_MAX = (1 << 64) - 1
SITE_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
    r"(?::\d{1,5})?(?:/[^\s*{}]*)?\Z"
)
# Full sudo command line that reboots the whole box. Set for the ROOT
# terminal user only — a reboot is the one Danger-zone action that
# crosses the user boundary (Restart all bounces the caller's own unit
# and needs no sudo at all), so on a multi-user box it must not be one
# user's power over another's sessions. Empty everywhere else, which
# hides the card and 404s the route.
#
# Its whole reason to exist: a kernel or libc patch installs on disk and
# takes effect at a boot, and unattended patching deliberately never
# reboots (see the box's apt policy). Without this the box has no way to
# finish those updates at all — nobody inside it can reboot.
REBOOT_CMD = os.environ.get("AGENT_BOX_REBOOT_CMD", "")
# Socket of the root reboot helper (modules/src/reboot-helper.py), the
# fallback when REBOOT_CMD cannot run because the disk is gone (issue 1054).
# Empty on a box without the helper.
REBOOT_SOCKET = os.environ.get("AGENT_BOX_REBOOT_SOCKET", "")
# How long the normal reboot command gets before the helper is tried. A
# failed disk may HANG the exec instead of failing it.
REBOOT_CMD_TIMEOUT_S = 15
# The distro's own "a reboot would apply something" marker: Debian and
# Ubuntu's update machinery creates it, and the .pkgs file beside it
# lists what asked. Both are world-readable, so the card reports WHY a
# reboot is pending with no privilege at all. A NixOS box has neither
# file and simply shows the card with no reason line.
REBOOT_REQUIRED = "/run/reboot-required"
# Per-user, no-argument privileged helper (issue 91). Passwords are sent
# as JSON on stdin, never argv or environment, and helper output is never
# reflected into HTTP responses.
PASSWORD_CMD = os.environ.get("AGENT_BOX_PASSWORD_CMD", "")
# Webhook subscriptions panel (issue #227). The pinned local-webhook
# script plus the state directory its filter files live in; both set by
# the module only when the webhook receiver is enabled, so the panel and
# its routes simply do not exist otherwise. The daemon never parses or
# writes a filter file itself — it runs the script's own CLI, which owns
# topic parsing, TTL stamping, the atomic replace and its lock.
WEBHOOK_SCRIPT = os.environ.get("AGENT_BOX_WEBHOOK_SCRIPT", "")
WEBHOOK_STATE_DIR = os.environ.get("AGENT_BOX_WEBHOOK_STATE_DIR", "")
# Where a sender POSTs, printed on the panel so the URL to register is on
# the page instead of behind `agent-box-webhook url` in a session.
# Set by the module for a terminal user whenever the receiver is enabled,
# which is exactly when caddy serves that path; empty on a dev rig, and
# then the panel simply says nothing about the endpoint.
WEBHOOK_URL = os.environ.get("AGENT_BOX_WEBHOOK_URL", "")
# Interpreter for the above. The daemon's own is a fine fallback for a
# dev run; the module passes the same python the receiver unit uses.
WEBHOOK_PYTHON = os.environ.get("AGENT_BOX_WEBHOOK_PYTHON", "") or sys.executable
WEBHOOKS = bool(WEBHOOK_SCRIPT and WEBHOOK_STATE_DIR)
# Whether the box MEANT to have webhooks: every AGENT_BOX_WEBHOOK_* the
# unit passed, whether or not it passed the two the panel runs on. Read
# here with the rest rather than scanned when the page renders, so the
# panel's answer depends on what this unit was handed and not on whatever
# a later caller happens to have in its environment.
WEBHOOK_CONFIGURED = sorted(
    name for name, value in os.environ.items()
    if name.startswith("AGENT_BOX_WEBHOOK_") and value)
# The dispatch script the receiver runs on a match. Run here only in its
# --preamble mode, which spawns nothing: it prints the prompt the next
# match would start a session with, so the standing-watch panel shows what
# a watch DOES instead of restating why it exists (#259).
HOOK_SPAWN_CMD = os.environ.get("AGENT_BOX_HOOK_SPAWN_CMD", "")
# Portal → box session handover (issue #541). The portal signs a
# short-lived Ed25519 JWT naming a portal USER and PROJECT; this daemon
# verifies it and mints a box session, so a browser already signed in to
# the portal never sees the box's basic-auth prompt. The wire contract is
# docs/portal-handoff.md, and the portal is held to it — nothing below
# accepts a token shape that file does not describe.
#
# The granularity is user x project, NOT user x box (decided on #541), so
# the token carries no box identity and the same token works at every box
# hosting that project. Authorization is therefore NOT the signature: it is
# whether THIS user declares exactly that (sub, project) pair below. The
# signature only proves the portal said it.
PORTAL_ISSUER = os.environ.get("AGENT_BOX_PORTAL_ISSUER", "")
PORTAL_REDIRECT_URL = os.environ.get("AGENT_BOX_PORTAL_REDIRECT_URL", "")
# Where the portal publishes its signing keys. Derived from the ISSUER, not
# from anything in the token: a `jku`/`kid` that could point the box at a
# key server of the caller's choosing would make the signature check
# meaningless. An explicit override exists for a portal that publishes
# elsewhere, but it is still box CONFIGURATION, never token content.
PORTAL_JWKS_URL = os.environ.get("AGENT_BOX_PORTAL_JWKS_URL", "") or (
    PORTAL_ISSUER.rstrip("/") + "/.well-known/jwks.json"
    if PORTAL_ISSUER else "")
# How long a fetched key set is trusted before a refetch. Keys rotate on the
# portal's schedule, and an unknown `kid` forces a refetch before this
# expires anyway, so this is the ceiling on how long a WITHDRAWN key stays
# usable rather than how quickly a new one is picked up.
JWKS_TTL = 3600
# Hard ceiling on trusting a cached key set, outage or not (issue #634):
# the TTL plus one hour of grace for a portal that is briefly unreachable.
JWKS_MAX_STALE = 2 * JWKS_TTL
# Floor between refetches triggered by an unknown `kid`. Without it the
# unauthenticated handover route is an outbound-request amplifier: a caller
# minting tokens with random `kid`s would have the box hammer the portal.
JWKS_REFETCH_FLOOR = 60
# Cap on the key document, so a hostile or broken endpoint cannot hand the
# daemon an unbounded body.
JWKS_MAX_BYTES = 262144
# The portal account this linux user answers to, and optionally the project
# within it. PORTAL_USER is the mapping; PORTAL_PROJECT only narrows it, and
# is absent on the MVP portal, which mints no project claim.
PORTAL_USER = os.environ.get("AGENT_BOX_PORTAL_USER", "")
PORTAL_PROJECT = os.environ.get("AGENT_BOX_PORTAL_PROJECT", "")
# Ed25519 verification shells out to openssl rather than importing a JWT
# library: this daemon is deliberately stdlib-only (see the header), and
# openssl is already a dependency of the auth path that mints the cookie
# secrets. `pkeyutl -rawin` is openssl 3.
OPENSSL = os.environ.get("AGENT_BOX_OPENSSL", "openssl")
# Where minted sessions and spent token ids live. Under the user's own
# config dir, 0700, so a session is exactly as durable as the box (it
# survives a daemon restart and a reboot, which a browser cookie lasting
# a day requires).
WEB_SESSION_DIR = os.environ.get("AGENT_BOX_WEB_SESSION_DIR", "") or (
    os.path.join(os.path.dirname(ENV_FILE), "web-sessions")
    if ENV_FILE else "")
# 1 day (decided on #541). Enforced against the stored record, not the
# browser's Max-Age: the browser's copy is a hint, and a cookie that
# outlives its record is refused by portal_session_check.
SESSION_TTL = 86400
# Hard ceiling on the handover token's own lifetime, whatever `exp` says.
# The token is a redirect carrier; the portal is asked for 60s.
TOKEN_MAX_TTL = 300
# Clock-skew allowance on `iat`/`exp`, both directions.
TOKEN_LEEWAY = 60
# Largest handover body this daemon will read. An Ed25519 JWT is a few
# hundred bytes, so this is generous by two orders of magnitude — it exists
# because the handover route is the one UNAUTHENTICATED path here, and
# _read_form allocates whatever Content-Length claims. Without a bound, an
# anonymous caller sizes the daemon's memory, and concurrent callers
# multiply it.
TOKEN_MAX_BYTES = 16384
# How much of an over-sized body the 413 response below will still read and
# discard before closing. Answering 413 and closing with the body still in
# flight races caddy's own write of it: the kernel RSTs a socket closed with
# unread bytes queued, and caddy reports that to the client as a 502 instead
# of relaying our 413 (same class of race as the CSRF 403 fix a few lines
# down, PR #152). Draining avoids it, but only up to a bound of its own -
# _read_form's memory concern does not go away just because the caller is
# over TOKEN_MAX_BYTES rather than over some larger number. A body past this
# bound is not a token anybody sends by mistake, so it is refused unread,
# 502 race and all.
HANDOFF_DRAIN_MAX_BYTES = 1 << 20
# Whether the handover route is usable at all is decided by
# portal_handoff_enabled() (issue #774): a box with no portal keys, or with
# no CURRENT portal user (nothing declared and no transfer has ever set
# one), serves no handover route, which keeps the unauthenticated endpoint
# off boxes that were never provisioned for it. It is a function rather
# than a constant because a portalUser transfer can change the answer
# without a daemon restart. PORTAL_PROJECT is deliberately never part of
# that gate: it narrows an already-valid mapping, it does not create one.


def webhook_unavailable():
    """Why this box shows no webhook panel — or None when it shows one.

    Rendering nothing at all is how #425 came in: a fresh native box had
    no panel, and the page gave its operator no way to tell a feature that
    is OFF from one that is wired up wrong. An absence looks the same
    either way, so the report had to start with a bug hunt. Three states,
    and only the first is a choice anybody made:

      - Off. No webhook variable reaches this daemon at all, because the
        box renders no receiver. Nothing is broken; one line says so.
      - Half configured. Some webhook variable arrived and the ones this
        panel runs on did not. That is #426 exactly — the module set
        AGENT_BOX_WEBHOOK_SCRIPT on the settings unit, the native renderer
        set it only in the agent-box-webhook CLI wrapper, and the panel
        vanished on every native box.
      - Pinned at a path that is not there. #425's second half: the
        declared webhook.py had no owner and nothing installed it. Every
        route here forks that file, so the panel would render empty and
        each button would fail for a reason the page never states.
    """
    if not (WEBHOOK_CONFIGURED or HOOK_SPAWN_CMD):
        return ("Automations are not enabled for this agent-box. An "
                "administrator can enable webhook support in its "
                "configuration.")
    missing = [name for name, value in
               (("AGENT_BOX_WEBHOOK_SCRIPT", WEBHOOK_SCRIPT),
                ("AGENT_BOX_WEBHOOK_STATE_DIR", WEBHOOK_STATE_DIR))
               if not value]
    if missing:
        return ("Automations are unavailable because setup is incomplete: "
                "this page was given no "
                + " and no ".join("<code>%s</code>" % html.escape(name)
                                  for name in missing)
                + ". Report this message to the administrator.")
    if not os.path.isfile(WEBHOOK_SCRIPT):
        return ("Automations are unavailable because a required file "
                "<code>%s</code> is not there, so nothing on this page can "
                "run. Events are not arriving either. Report this message "
                "to the administrator."
                % html.escape(WEBHOOK_SCRIPT))
    return None


# Env var names (KEY_RE) come from the spliced env-store library above: the
# charset a shell / systemd EnvironmentFile accepts as a variable name, and
# the same one the CLIs enforce.
# Session names: same charset the supervisor and CLI enforce (they
# land in tmux -t targets and URLs). Every render and publish path filters
# through this, so a name it rejects is not merely unlisted — that session
# has no tab, no delete/restart button and no subscriptions row, while it
# keeps running and receiving events (issue #236).
#
# The bound is therefore whatever the name-minting paths can emit, not a
# round number: the dispatch wrapper's hook-<source key>-<4 hex> reaches 150
# characters for GitHub's own maxima (39-character owner + "/" + 100-
# character repo). Shortening a name to fit is NOT an option — two repos
# sharing a prefix would collapse onto one name — so the UI stretches
# instead (the tab label ellipsizes, with the full name as its tooltip).
# Mirrored by the CLI's NAME_MAX and the module's session-name assertion;
# it stays far below what a filter.<user>-<session>.json filename allows.
NAME_MAX = 150
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,%d}\Z" % NAME_MAX)
# Names a session may never take: each already means something else under
# TERM_BASE, and a session path is what the vhost sends everything ELSE
# there to. A session called "settings" would shadow the settings page —
# or, worse, be shadowed BY it and become unreachable with no hint why.
# "token" and "ws" are ttyd's own endpoints, reached without a trailing
# slash, which is the one shape a session path cannot be told apart from.
# Mirrored by the CLI's own check and by the module's session-name
# assertion, so a name is refused wherever it is typed.
RESERVED_NAMES = frozenset(("settings", "downloads", "receive", "webhook",
                            "sessions", "token", "ws", "auth"))
# Subscription topics: "source:owner/repo", or the prefix "source:owner/*"
# (local-webhook 0.13.0 dropped "*" and "source:*" as topics). The
# panel only ever posts back a topic it just rendered, and the CLI is
# exec'd as an argv list with no shell, so this is a sanity bound rather
# than a quoting defence — it keeps a malformed form value from reaching
# the subscription file at all.
TOPIC_RE = re.compile(r"^[A-Za-z0-9_.:/*-]{1,128}\Z")
# A webhook source name, as `agent-box-webhook setup` validates it
# (letters, digits, _ and -). The secret route resolves a name to a file
# inside the state dir, so this is the check that keeps a path out of it.
SOURCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")

# The agent user's home. A session's working directory defaults to it
# and the working-directory picker (below) browses within it: the
# daemon runs AS the user with ProtectHome=false, so it could read the
# whole tree, but a session only ever runs somewhere the user owns and
# confining the picker to $HOME keeps the web surface from doubling as
# a filesystem browser. systemd sets $HOME for User=; fall back to the
# passwd entry so a bare dev invocation still resolves it.
HOME_DIR = os.path.realpath(
    os.environ.get("HOME") or os.path.expanduser("~" + USER)
)

# Temporary upload capabilities share their on-disk protocol with the CLI
# that mints and revokes them. The include sits after HOME_DIR because that
# is the one host-provided value the shared library deliberately consumes.
@@include-verbatim:lib/receive.py@@

# Security keys for browser-signed SSH (issue #1117).
@@include-verbatim:lib/sk-keys.py@@


def session_url(name):
    """Where one session's terminal lives. SESSION_RE names are URL-safe
    as they stand; the trailing slash is what the vhost matches on."""
    return TERM_HOME + name + "/"


def resolve_browse_dir(raw):
    """Map a user-typed directory prefix to an absolute path CONFINED
    to HOME_DIR, or None if it escapes. "", "~" and "~/" mean HOME;
    "~/x" and absolute paths are honoured; anything else is relative to
    HOME. Only the directory portion is resolved — the caller lists its
    immediate children. realpath collapses .. and symlinks BEFORE the
    containment check, so neither can climb out of HOME."""
    raw = (raw or "").strip()
    if raw in ("", "~", "~/"):
        return HOME_DIR
    if raw.startswith("~/"):
        candidate = os.path.join(HOME_DIR, raw[2:])
    elif raw.startswith("/"):
        candidate = raw
    else:
        candidate = os.path.join(HOME_DIR, raw)
    candidate = os.path.realpath(candidate)
    if candidate == HOME_DIR or candidate.startswith(HOME_DIR + os.sep):
        return candidate
    return None


def list_subdirs(abs_dir):
    """Immediate subdirectory names of abs_dir, sorted case-folded and
    capped. is_dir() follows symlinks (a symlinked checkout is a valid
    cwd); an unreadable or non-directory path yields []."""
    try:
        entries = list(os.scandir(abs_dir))
    except OSError:
        return []
    names = []
    for entry in entries:
        try:
            if entry.is_dir():
                names.append(entry.name)
        except OSError:
            continue
    names.sort(key=str.lower)
    return names[:500]


def resolve_session_cwd(raw):
    """Turn the add form's working-directory field into the value
    stored in sessions.json, or raise ValueError with a user-facing
    message. HOME (the "~" default) is stored as None so the supervisor
    keeps its default-to-home behaviour and the file stays portable;
    any other directory is stored as an absolute path. The path must
    already exist — tmux new-session -c fails on a missing cwd."""
    abs_dir = resolve_browse_dir(raw)
    if abs_dir is None:
        raise ValueError("Working directory must be inside your home directory.")
    if not os.path.isdir(abs_dir):
        raise ValueError("Working directory does not exist: %s" % raw.strip())
    return None if abs_dir == HOME_DIR else abs_dir


def valid_password(password):
    """Accept password-manager symbols; form fields cannot contain LF/CR."""
    return 16 <= len(password) <= 64 and not any(
        char in password for char in "\r\n"
    )


def read_keys():
    """The sorted KEY names in the env file — never their values.

    The UI must not be able to surface a stored secret, so the page asks for
    names only. Reading and writing the file itself is the env-store
    library's job (issue #212), including the multi-line values a PEM needs.
    """
    return keys(ENV_FILE)


def set_key(key, value):
    update(ENV_FILE, [(key, value)], ENV_HEADER)


def delete_key(key):
    update(ENV_FILE, [], ENV_HEADER, drop=[key])


def delete_keys(names):
    """Remove a group of related secrets in one locked env-store update."""
    update(ENV_FILE, [], ENV_HEADER, drop=list(names))


def profile_path(name):
    return os.path.join(PROFILES_DIR, name + ".env")


def read_profiles():
    """name -> {"reserved": {KEY: value}, "env": [KEY, ...]}.

    A profile file IS an env-store file in another directory, so it is read
    by the store's one parser (issue #212) rather than by a KEY=value loop of
    this page's own — which is what lets a SYSTEM_PROMPT span lines here, in
    `agent-box-profile show`, and at spawn, all three alike.

    Reserved values come back because the editor pre-fills them. The env half
    is names only, and no caller is given the values: `agent-box-profile show`
    and `env ls` both keep that rule, and a profile is where a token ends up.
    """
    out = {}
    try:
        names = sorted(os.listdir(PROFILES_DIR))
    except OSError:
        return out
    for entry in names:
        if not entry.endswith(".env"):
            continue
        name = entry[:-len(".env")]
        if not PROFILE_NAME_RE.fullmatch(name):
            continue
        data = as_dict(load(profile_path(name)))
        out[name] = {
            "reserved": {k: data.get(k, "") for k in PROFILE_RESERVED},
            "env": sorted(k for k in data if k not in PROFILE_RESERVED),
        }
    return out


def profile_env_key_error(key):
    """Validate custom environment names consistently for both profile forms."""
    if key in PROFILE_RESERVED:
        return "%s is already a profile option. Set it in the form above." % (
            PROFILE_RESERVED_LABELS.get(key, "That name"))
    if not KEY_RE.match(key):
        return ("Invalid setting name. Use letters, digits and underscores; "
                "do not start with a digit.")
    return None


def profile_write(name, assignments, drop=(), must_exist=False):
    """One read-modify-write on a profile, under the store's own lock.

    `must_exist` belongs to that same critical section, not to an
    `os.path.exists` in the caller: outside the lock a concurrent
    /profiles/delete lands between the check and the write, and the write
    recreates the profile that was just deleted. Returns False when it was
    gone.
    """
    return update(profile_path(name), assignments, profile_header(name),
                  drop=drop, must_exist=must_exist)


def profile_remove(name):
    """Delete under the SAME lock profile_write takes. Without it a save can
    read the file, this can unlink it, and the save can then write it back —
    a profile the operator deleted, quietly recreated.

    Deleting the default profile clears the default rather than promoting
    another one, so the next session asks which worker to start."""
    path = profile_path(name)
    try:
        with locked(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    except OSError:
        # The lock itself is unavailable (the directory is gone, say). There
        # is then nothing to delete either.
        pass
    clear_default_profile(name)


def secrets_enabled():
    return bool(SECRET_BIN and SECRET_SOCKET)


# `list` answers are served stale-while-revalidate: the Profiles panel asks
# once per profile on every render and each ask forks a CLI (about 100 ms).
# An answer younger than SECRET_LIST_FRESH is used as is; an older one, up
# to SECRET_LIST_STALE, is used too while ONE background call replaces it.
# Any other verb changes what a list would say, so it bumps the generation:
# every cached answer from before it is then too old to use and the next
# render waits for a real one.
SECRET_LIST_FRESH = 30.0
SECRET_LIST_STALE = 300.0
_secret_list_cache = {}      # profile -> (generation, stamp, entries)
_secret_list_refreshing = set()
_secret_generation = 0
_secret_list_lock = threading.Lock()


def secret_call(profile, verb, name="", value=None):
    """One `agent-box-secret` call for `profile`: (True, payload) or
    (False, message). The value goes in on stdin, never argv, and no
    response carries one (the broker has no verb that reads a value back)."""
    if verb == "list":
        return _secret_call(profile, verb, name, value)
    # Bumped before AND after: a list that started in between read the
    # pre-edit state and must not be accepted as fresh, and a call that
    # failed or timed out may still have changed the broker.
    _bump_secret_generation()
    try:
        return _secret_call(profile, verb, name, value)
    finally:
        _bump_secret_generation()


def _bump_secret_generation():
    global _secret_generation
    with _secret_list_lock:
        _secret_generation += 1


def _secret_call(profile, verb, name, value):
    cmd = [SECRET_BIN, "--socket", SECRET_SOCKET, "--profile", profile,
           "--json", verb]
    if name:
        cmd.append(name)
    if value is not None:
        cmd.append("--stdin")
    try:
        done = subprocess.run(cmd, input=value, capture_output=True,
                              text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False, "The secret broker did not answer."
    if done.returncode != 0:
        text = (done.stderr or "").strip().splitlines()
        text = text[-1] if text else "The secret broker refused that."
        return False, text.replace("agent-box-secret: ", "", 1)[:300]
    try:
        payload = json.loads(done.stdout)
    except ValueError:
        return False, "The secret broker gave an answer this page cannot read."
    return True, payload if isinstance(payload, dict) else {}


def secret_entries(profile, fresh=False):
    """[{name, configured}] for one profile, or None when the broker is off or
    cannot be asked. A removed secret stays listed (configured false): the
    broker keeps its name reserved, and env-exec still strips that name from
    the assistant's environment. `fresh` skips the cache, for a check whose
    wrong answer would be saved (a cached list is only good for display)."""
    if not secrets_enabled():
        return None
    if fresh:
        return _fetch_secret_list(profile)
    now = time.monotonic()
    with _secret_list_lock:
        hit = _secret_list_cache.get(profile)
        generation = _secret_generation
        if hit is not None and hit[0] == generation:
            age = now - hit[1]
            if age < SECRET_LIST_FRESH:
                return [dict(item) for item in hit[2]]
            if (age < SECRET_LIST_STALE
                    and profile not in _secret_list_refreshing):
                _secret_list_refreshing.add(profile)
                threading.Thread(target=_refresh_secret_list,
                                 args=(profile,), daemon=True).start()
                return [dict(item) for item in hit[2]]
            if age < SECRET_LIST_STALE:
                return [dict(item) for item in hit[2]]
    return _fetch_secret_list(profile)


def _fetch_secret_list(profile):
    with _secret_list_lock:
        generation = _secret_generation
    ok, payload = secret_call(profile, "list")
    if not ok:
        return None
    entries = [{"name": item.get("name", ""),
                "configured": bool(item.get("configured"))}
               for item in payload.get("secrets", []) if isinstance(item, dict)]
    with _secret_list_lock:
        if generation == _secret_generation:
            _secret_list_cache[profile] = (generation, time.monotonic(),
                                           entries)
    return [dict(item) for item in entries]


def _refresh_secret_list(profile):
    try:
        _fetch_secret_list(profile)
    finally:
        with _secret_list_lock:
            _secret_list_refreshing.discard(profile)


def read_profile_secrets(profiles):
    """{profile: entries} for every profile; empty when the broker is off."""
    out = {}
    if not secrets_enabled():
        return out
    for name in profiles:
        entries = secret_entries(name)
        if entries is not None:
            out[name] = entries
    return out


def harness_key_taken_by_secret(profile, key):
    """The refusal text when `key` is already a broker secret name of this
    profile, else "". env-exec strips every broker name from the assistant's
    environment, so a harness setting of that name would silently never
    arrive - refuse it where it is written instead."""
    for item in secret_entries(profile, fresh=True) or []:
        if item["name"] == key:
            return ("%s is already a secret of profile %s, which the assistant "
                    "never sees, so it cannot also be a harness setting. A "
                    "removed secret keeps its name reserved too. Pick another "
                    "name." % (key, profile))
    return ""


# The default profile: ONE pointer file naming it, the same one
# `agent-box-profile default` writes. A pointer is at most one default by
# construction, where a DEFAULT=true key could be set in two profiles at once.
DEFAULT_PROFILE_FILE = os.path.join(PROFILES_DIR, ".default")


def read_default_pointer():
    """The name the pointer holds, "" when none or not a profile name. Not
    checked against the profiles on disk: callers that offer it compare
    against the list they already read."""
    try:
        with open(DEFAULT_PROFILE_FILE, encoding="utf-8") as fh:
            name = fh.readline().strip()
    except OSError:
        return ""
    return name if PROFILE_NAME_RE.fullmatch(name) else ""


def default_profile(profiles):
    """The default profile when it still exists, else "" - a pointer at a
    profile deleted by hand reads as no default, as it does in the CLI."""
    name = read_default_pointer()
    return name if name in profiles else ""


def _set_default_profile(name):
    """Write `name` while the caller holds DEFAULT_PROFILE_FILE's lock."""
    if not name:
        try:
            os.unlink(DEFAULT_PROFILE_FILE)
        except OSError:
            pass
        return
    os.makedirs(PROFILES_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".default.", dir=PROFILES_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(name + "\n")
        os.replace(tmp, DEFAULT_PROFILE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def set_default_profile(name):
    """Point the default at `name`, or clear it for "".

    The sidecar lock makes an explicit choice atomic with the post-login
    fill below. The pointer itself is still written by temp file + rename,
    so an unlocked reader never sees half a name.
    """
    with locked(DEFAULT_PROFILE_FILE):
        _set_default_profile(name)


def clear_default_profile(name):
    """Clear only if `name` is still the default.

    Used by profile deletion and the star toggle's stale-tab guard. The
    comparison belongs under the same lock as the unlink, or a choice made
    between those two operations would be erased.
    """
    with locked(DEFAULT_PROFILE_FILE):
        if read_default_pointer() == name:
            _set_default_profile("")


def ensure_default_profile(name):
    """Fill an empty/dangling default without replacing a user choice."""
    with locked(DEFAULT_PROFILE_FILE):
        if not default_profile(read_profiles()):
            _set_default_profile(name)


def profile_launch(name, harness=""):
    """`agent-box-profile launch` for `name`, or None when it cannot answer.

    The ONE resolver (#337): the harness a profile starts and the arguments
    it starts with are its answer, not this page's. Used on write (so a
    profile that sets something its harness cannot use says so at once,
    rather than at the next session start) and on session add.
    """
    # Callers check PROFILE_BIN themselves before offering a profile at all
    # (see render_profile_options), so reaching here without one is a bug
    # rather than a state to report — but returning None would report it as
    # "that profile is gone", which is the wrong thing to go looking for.
    if not PROFILE_BIN:
        return None
    try:
        out = subprocess.run(
            [PROFILE_BIN, "launch", name] + ([harness] if harness else []),
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        resolved = json.loads(out.stdout)
    except ValueError:
        return None
    # json.loads takes any JSON value. A resolver that printed `[]`, `"x"` or
    # `null` would reach .get() below as an AttributeError — a 500 with a
    # traceback, in place of the answer this function exists to give.
    return resolved if isinstance(resolved, dict) else None


# Seconds a request thread waits for the sessions.json sidecar lock before
# refusing (issue #633). The shell writers' `flock -w 10` bound, spelled the
# same way and for the same reason: a wedged holder must never park a
# request thread forever. Named rather than inline so the tests can shorten
# it, exactly as REGISTRY_LOCK_WAIT lets them shorten the shell side.
SESSIONS_LOCK_WAIT = 10


class RegistryBusy(Exception):
    """The sessions.json sidecar lock could not be taken (issue #633).

    Raised by sessions_lock INSTEAD of running the body, so a mutation
    route changes nothing at all: the registry is byte-for-byte what it
    was, and the caller gets a 503 it can retry. The shell writers answer
    the same situation with exit 75 (EX_TEMPFAIL); the reasoning for both
    is written down once, in modules/src/lib/registry.sh.

    Distinct from RegistryUnreadable, which is about the CONTENT of a file
    this daemon did read. This one says nothing was read at all.
    """


@contextlib.contextmanager
def sessions_lock():
    """Serialize one read_sessions -> write_sessions pair (issue #254).

    The protocol itself — the sidecar path, the primitive, the bound, and why
    a rename is not enough — is written down once, in
    modules/src/lib/registry.sh, which the four SHELL writers splice in. This
    is the fifth writer and the only one that is python, so it takes the same
    flock(2) on the same sidecar file through fcntl instead. What has to agree
    across the two languages is exactly that file's contract, and
    tests/test-registry.py checks it from both sides.

    Two things are true here and nowhere else. This daemon is a
    ThreadingHTTPServer, so it races ITSELF as well as the four shell writers
    (each fcntl.flock call opens its own description, so its own threads
    serialize too). And the loss it caused was worse than a lost row:
    reverting hasRun / boxSessionId / the cleared initialPrompt left a RUNNING
    session the supervisor treated as a first spawn next time it died,
    re-firing the kickoff prompt against a new id and orphaning the
    transcript. That particular cost is being taken off the table separately
    (issue #282): the supervisor keeps its own observations in
    ~/.local/state/agent-box/session/ and reads the registry copy only as a
    migration fallback, so what a lost update here can revert is intent —
    which the operator can see and re-state — and not the record of a
    conversation. The lock stays either way: intent is worth as much.

    fcntl precedent in this repo: password-helper.py's AUTH_ENV_LOCK.

    Fails CLOSED: a lock that cannot be created or taken raises
    RegistryBusy and the body never runs (issue #633). It used to run
    anyway, on the reasoning that an unlockable registry must not stop the
    web UI adding or deleting a session -- but the body is a
    read-modify-write, and running it unlocked at the one moment there is
    provably another writer is the pre-#254 lost update, reported to the
    operator as a success. The atomic rename at the end publishes a whole
    document; it does not make the read that produced it current. So the
    route answers 503 and the operator presses the button again, which is
    the cheaper of the two failures by a wide margin.
    """
    lock = None
    try:
        directory = os.path.dirname(SESSIONS_FILE) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # "a": create if absent, never truncate — the file is a lock, its
        # contents are irrelevant and other holders keep their offsets.
        lock = open(SESSIONS_FILE + ".lock", "a", encoding="utf-8")
    except OSError as exc:
        raise RegistryBusy("cannot open %s.lock: %s"
                           % (SESSIONS_FILE, exc.strerror or exc))
    try:
        # Bounded like the shell writers' `flock -w 10`: a request thread must
        # never park forever behind a wedged holder. The wait is what makes a
        # refusal rare; the refusal is what makes the wait safe to bound.
        deadline = time.monotonic() + SESSIONS_LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise RegistryBusy(
                        "timed out after %ss waiting for %s.lock: %s"
                        % (SESSIONS_LOCK_WAIT, SESSIONS_FILE,
                           exc.strerror or exc))
                time.sleep(0.05)
    except BaseException:
        lock.close()
        raise
    try:
        yield
    finally:
        lock.close()


# What write_sessions stamps on a registry that carries no version of its
# own. It never OVERWRITES one it read: see write_sessions.
REGISTRY_VERSION = 1


class RegistryUnreadable(Exception):
    """SESSIONS_FILE is there but is not a session registry (issue #279).

    Raised by load_sessions so a read-modify-write can refuse. It is a
    distinct answer from "there are no sessions", and conflating the two was
    the bug: every mutation route wrote {} back plus its own edit, so ONE
    click on Add session republished the registry with a single entry and
    delisted every other session for good -- hasRun, boxSessionId and stopped
    gone with them. Running panes survived as unmanaged tmux sessions that
    nothing respawns, and re-adding a name started a fresh conversation.
    """


def load_sessions():
    """Read SESSIONS_FILE as (sessions, version), for a read-modify-write.

    Raises RegistryUnreadable when the file exists but cannot be trusted:
    unreadable, not JSON, or a document whose top level or `.sessions` is
    not an object. A MISSING file is not an error -- that is a first boot,
    and creating the registry is exactly what an add does.

    Entries are returned VERBATIM, including any whose value is not a dict.
    read_sessions drops those for display, but dropping them here would make
    the next write delete them, which is the same data loss in a smaller
    place; and refusing the whole write over one odd entry would leave the
    web UI permanently unable to add or delete a session, with no repair
    path that does not need a shell.

    `version` is whatever the file carried, so write_sessions can put the
    same value back instead of stamping v1 over a document a newer box
    wrote.
    """
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, REGISTRY_VERSION
    except OSError as exc:
        raise RegistryUnreadable(
            "cannot read %s: %s" % (SESSIONS_FILE, exc.strerror or exc))
    except ValueError as exc:
        raise RegistryUnreadable(
            "%s is not valid JSON: %s" % (SESSIONS_FILE, exc))
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        raise RegistryUnreadable(
            '%s carries no {"sessions": {...}} object' % SESSIONS_FILE)
    return dict(data["sessions"]), data.get("version", REGISTRY_VERSION)


def read_sessions():
    """Return the sessions dict from SESSIONS_FILE for DISPLAY ({} on any
    problem), with entries that are not objects dropped.

    Here "the registry does not parse" and "there are no sessions" really
    are the same answer, and deliberately so: a page that renders an empty
    list beats a 500 on every route that merely mentions a session, and the
    supervisor moves a corrupt registry aside within a tick or two, so the
    empty list is transient. A route that WRITES must use load_sessions
    instead (issue #279) -- publishing this answer back is what deleted the
    other sessions.

    Callers that render or publish names filter through SESSION_RE
    themselves.
    """
    try:
        sessions, _ = load_sessions()
    except RegistryUnreadable:
        return {}
    return {k: v for k, v in sessions.items() if isinstance(v, dict)}


def gen_session_name(base_name, sessions, cwd=None):
    """Auto-generate a unique session name from base_name and the directory.

    The first session for base_name gets the bare name ("claude"); a later
    one that would collide is named after the directory it works in
    ("portal", then "portal-2"). Users rarely care what a session is called
    (rename at runtime via /rename), so this spares them inventing one — but
    the name is also all a row shows about WHICH session it is, and a random
    "claude-a3f9" said nothing, so two auto-named sessions under one project
    tree were indistinguishable and the wrong transcript got downloaded
    (issue #277).

    `base_name` is the profile name when the session was started with one,
    else the agent — the caller (the /sessions/add handler) resolves that,
    since only it knows whether a profile was given. Either way it is
    already one of AGENTS/"shell" or a name PROFILE_NAME_RE has passed, so
    it already matches SESSION_RE; `cwd` is None for home (whose basename is
    the user's own name and names nothing) or an absolute path this daemon
    has resolved. Keeping the mirror in session-cli.sh's gen_name in step is
    deliberate: both creation paths must name a session the same way,
    profile included — two profiles on the same harness ("triage" and
    "reviewer", both claude) used to mint "claude" and "claude-2",
    indistinguishable for the reason issue #277 named in the first place.

    RESERVED_NAMES count as taken: the directory branch below would happily
    name a session after ~/settings or ~/ws, and that is precisely the name
    the vhost cannot route to a terminal.
    """
    taken = set(sessions) | RESERVED_NAMES
    if base_name not in taken:
        return base_name
    base = re.sub(r"[^A-Za-z0-9_-]", "-", os.path.basename((cwd or "").rstrip("/")))
    base = base.strip("-")
    if base and len(base) <= NAME_MAX - 2:
        if base not in taken:
            return base
        for suffix in range(2, 10):
            candidate = "%s-%d" % (base, suffix)
            if candidate not in taken:
                return candidate
    # No usable directory name, or nine sessions already work in that one:
    # random cannot collide the way a tenth "-N" guess would.
    for _ in range(1000):
        candidate = "%s-%s" % (base_name, secrets.token_hex(2))
        if candidate not in taken:
            return candidate
    # Astronomically unlikely fallback: a longer token can't be taken.
    return ("%s-%s" % (base_name, secrets.token_hex(8)))[:NAME_MAX]


def write_sessions(sessions, version=REGISTRY_VERSION):
    """Atomically rewrite SESSIONS_FILE (0600) with the given dict.

    Same tempfile-in-directory + os.replace dance as envstore.save. The
    supervisor in the agent unit picks the change up within ~2s.

    `version` is the one load_sessions read back, so a document written by a
    newer box keeps its own version rather than being silently downgraded to
    1 by whichever route the operator happened to press first (issue #279).
    This daemon does not understand a v2 registry, but stamping v1 on it
    tells every other reader that it does.
    """
    directory = os.path.dirname(SESSIONS_FILE) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".sessions.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": version, "sessions": sessions}, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, SESSIONS_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_session_start_notices = {}


def ensure_harness_profile(agent):
    """Offer the signed-in worker in Add session, preserving user choices.

    An explicit successful login can recreate a deleted starter profile;
    ordinary supervisor seeding still respects its once-per-name stamp.
    A name already used for another harness belongs to the user. When the
    box has no valid default, make this starter profile the default so
    profile-driven entry points such as WhatsApp can start a worker. A later
    sign-in never replaces an existing default.
    """
    if not PROFILE_BIN:
        return None, []
    index = 1
    while True:
        name = agent if index == 1 else "%s-%d" % (agent, index)
        path = profile_path(name)
        with locked(path):
            if not os.path.lexists(path):
                save(path, [("HARNESS", agent)], profile_header(name))
            data = as_dict(load(path))
        if data.get("HARNESS") == agent:
            resolved = profile_launch(name)
            if resolved and resolved.get("harness") == agent:
                ensure_default_profile(name)
                return name, [str(a) for a in (resolved.get("args") or [])]
            return None, []
        index += 1


def ensure_harness_session(agent, remote_control, only_rc=False,
                           remote_control_daemon=False,
                           remote_control_server=False,
                           raise_capacity=False):
    """Auto-start one session for `agent` the moment its connect card
    signs in (issue #504), so install+login leaves an actual running
    session behind rather than just a signed-in CLI nobody has started yet.

    Skipped if the user already has ANY session on that harness -- a repeat
    sign-in (a token refresh, "Sign in again") must not mint a second one
    every time the card cycles through "connected". Every harness gets a
    reusable starter profile, with its launch arguments resolved just like
    Add session. This happens here rather than waiting for the supervisor's
    next `agent-box-profile seed`, so a lazily installed harness is usable by
    profile-driven entry points immediately (issue #818). When no valid
    default exists, the starter becomes it; an existing default is a user
    choice and is never replaced.

    `remote_control` defaults to each harness's original behavior. Claude's
    is a flag on the ordinary TUI, so that session is both a normal worker
    AND immediately visible to desktop/mobile. `remote_control_daemon` selects
    the persistent process shared by the harness's app-created conversations.
    `remote_control_server` remains a compatibility input for Claude. Codex's
    legacy remote_control=true also selects its app-server pairing daemon
    (codex-remote-control.sh). The connect card
    only SIGNS IN (`codex login --device-auth`); it pairs nothing. Pairing
    is the /codex/pairing API below, or Enter in an rc session's pane. So
    by default what closes issue #504's "a codex session running" is a real
    interactive session (remoteControl: false), and a box configured with
    AGENT_BOX_CODEX_SESSION_DEFAULT=daemon gets the daemon instead (issue
    #780). The legacy `remote-control` value remains accepted.

    `only_rc` narrows "already has a session" to "already has a REMOTE-CONTROL
    one", for the pairing API (issue #780): a TUI codex session cannot be
    paired, so it does not count there. `raise_capacity` lets that caller
    answer 503 itself instead of getting the card's notice string.
    """
    if agent not in AGENTS:
        return
    profile, args = None, []
    try:
        profile, args = ensure_harness_profile(agent)
    except OSError:
        # Profile storage failure must not undo a successful login or
        # prevent its worker from starting.
        pass
    daemon = bool(remote_control_daemon or remote_control_server
                  or (agent == "codex" and remote_control))
    if daemon:
        # A Remote Control server has no worker profile of its own. The
        # connected app selects a conversation's model and settings. The
        # ensured profile remains available as the default for normal workers.
        profile, args = None, []
    try:
        with sessions_lock():
            sessions, version = load_sessions()
            if only_rc:
                # A stopped rc session is parked, not running, and the
                # supervisor never starts it by itself: reviving it is what
                # `agent-box-session restart` does (clear the flag), so do
                # that rather than wait on a daemon nobody will start.
                rc = [s for s in sessions.values()
                      if isinstance(s, dict) and s.get("agent") == agent
                      and session_is_daemon(s)]
                if rc and all(s.get("stopped") for s in rc):
                    rc[0].pop("stopped", None)
                    rc[0].pop("hibernatedAt", None)
                    rc[0].pop("hibernationGeneration", None)
                    write_sessions(sessions, version)
                if rc:
                    return
            elif any(isinstance(s, dict) and s.get("agent") == agent
                     for s in sessions.values()):
                return
            name = gen_session_name(agent, sessions)
            sessions[name] = {
                "agent": agent,
                "skipPermissions": True,
                "remoteControl": remote_control,
                "remoteControlDaemon": daemon,
                # Compatibility for releases before issue #915.
                "remoteControlServer": bool(remote_control_server
                                            or (daemon and agent == "claude")),
                "remoteControlName": None,
                "workingDirectory": None,
                "extraArgs": args,
                "profile": profile,
                "initialPrompt": None,
                "resumePrompt": None,
                "boxSessionId": None,
                "hasRun": False,
                "origin": "pairing" if only_rc else "sign_in",
                "createdAt": int(time.time()),
            }
            write_sessions(sessions, version)
            _session_start_notices.pop(agent, None)
    except SessionCapacityError as exc:
        if raise_capacity:
            raise
        _session_start_notices[agent] = "Signed in; session not started. " + str(exc)
        return _session_start_notices[agent]
    except (RegistryUnreadable, RegistryBusy, OSError):
        # Not the connect card's place to surface a broken or busy registry,
        # or a write that failed outright (disk full, a permission problem) --
        # the session list already reports the former loudly (issue #279),
        # and sign-in itself still succeeded either way. The pane is
        # already reaped by the time this runs, so there is no in-flight
        # request to retry against; the next full sign-in cycle tries
        # again the same way a first one would.
        pass


_tmux_error_at = -1e9   # monotonic stamp of the last logged tmux OSError


def tmux(*args):
    """Run a tmux command against the user's own server; None on OSError."""
    env = dict(os.environ)
    if TMUX_TMPDIR:
        env["TMUX_TMPDIR"] = TMUX_TMPDIR
    try:
        return subprocess.run(
            [TMUX_BIN, "-L", TMUX_SOCKET] + list(args),
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        # Missing/unrunnable tmux binary must not 500 the request. Rate
        # limited: the live feed's watcher runs this every second while a
        # page is open, and a permanently broken binary would otherwise
        # fill the journal with the same line.
        global _tmux_error_at
        now = time.monotonic()
        if now - _tmux_error_at > 60:
            _tmux_error_at = now
            sys.stderr.write("tmux: %s\n" % exc)
        return None


def live_sessions():
    proc = tmux("list-sessions", "-F", "#S")
    if proc is None or proc.returncode != 0:
        return set()
    return {line for line in proc.stdout.splitlines() if line}


def crashed_status(entry):
    """The exit status a crashed agent left on its registry entry, or None
    when the last pane did not crash.

    `died` is written by the pane epilogue (src/mark-stopped.sh) on a
    non-zero agent exit and cleared by the next spawn, so it describes the
    pane that is up NOW. It matters because tmux cannot: the crash branch
    leaves a post-mortem bash shell in the pane, which `tmux list-sessions`
    reports exactly like a running agent, and so did every surface built on
    it (issue #516).

    Read defensively -- the registry is edited by five programs in three
    languages, and a field this daemon only DISPLAYS must never be able to
    500 the page. A bool True is honoured as 0, this function's "crashed,
    status not recorded" -- the writer never records a 0, because a 0 exit
    is the clean one and takes the other branch -- so an entry written by
    hand still reads as dead rather than as healthy.
    """
    value = entry.get("died")
    if value is True:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def kill_session(name):
    """Kill one tmux session and say whether tmux reported success. The
    supervisor recreates it if it is still listed in sessions.json
    (= restart); delisting first makes it stay gone (= destroy)."""
    proc = tmux("kill-session", "-t", "=" + name)
    return proc is not None and proc.returncode == 0


# --- Session transcripts (issue #248) --------------------------------
# Every agent keeps its conversation as a local JSONL file under $HOME, so
# handing one to the user is a file this daemon can already read — it runs as
# the owner, and the transcript is served from where the agent writes it.
# Nothing is copied into ~/downloads (issue #132): that dir is the agent's
# own hand-off drop, and a copy there would be a second, stale transcript
# with a lifetime nobody owns.
#
# What the daemon canNOT do is guess the filename from a launch id alone.
# That id — read from the supervisor's session state, with sessions.json's
# boxSessionId as the migration fallback (issue #282) — names the SEGMENT the
# session was last launched with, and both agents move off it:
#   claude — a clear, a compact or a resume keeps the process but opens a NEW
#     transcript under a new uuid; the SessionStart hook records that live id,
#     keyed by the launch id (issue #223). Follow the record, exactly as the
#     supervisor does when it picks a --resume target.
#   codex — the rollout file is named after codex's own session uuid, which
#     the box never chooses. The supervisor finds it by the "agent-box
#     session <id>" marker it stamps into the kickoff prompt; same marker
#     here.
# So the file offered is the one a respawn would resume. Sessions whose
# transcript cannot be located (a codex session started with no prompt, hence
# no marker; a `shell` session; an agent the box knows no layout for) simply
# have no download button — see transcript_of.
CLAUDE_PROJECTS_DIR = os.path.join(HOME_DIR, ".claude", "projects")
CODEX_SESSIONS_DIR = os.path.join(HOME_DIR, ".codex", "sessions")
AGY_BRAIN_DIR = os.path.join(
    HOME_DIR, ".gemini", "antigravity-cli", "brain"
)
LIVE_ID_DIR = os.path.join(
    HOME_DIR, ".local", "state", "agent-box", "live-session-id"
)
SESSION_STATE_DIR = os.path.join(
    HOME_DIR, ".local", "state", "agent-box", "session"
)
CODEX_WAKE_DIR = os.path.join(
    HOME_DIR, ".local", "state", "agent-box", "codex-wake"
)
# Session ids, as claude's --session-id and the record filenames use them.
# Validated before it reaches a glob pattern or a path join, so it doubles as
# the path-safety check on a value read out of sessions.json.
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
# Codex rollout scan bounds. The marker sits in the first user turn, so the
# head of the file is enough; the file cap keeps one page render off a box
# with months of codex history (newest first, so the cap only ever drops
# rollouts far older than any listed session).
CODEX_HEAD_BYTES = 64 * 1024
CODEX_SCAN_MAX = 400
# The marker as it appears in a rollout: "[agent-box session <uuid>]" inside
# the JSON-encoded kickoff prompt, so the brackets are not worth matching.
CODEX_MARKER_RE = re.compile(rb"agent-box session ([0-9a-fA-F-]{36})")
# Transcript lookups are re-run on every render of the sessions panel, and
# the live feed re-renders it on every session state change. Memoize per box
# id for a few seconds: long enough to collapse a render burst, short enough
# that a segment rotation or a fresh codex rollout shows up while the operator
# is still looking at the page.
TRANSCRIPT_TTL = 5.0
# A transcript that WAS found does not move: its size and mtime are read
# fresh on every render, so only the expensive search for the path may be
# remembered for long. A miss keeps the short TTL so a new one appears soon.
TRANSCRIPT_PATH_TTL = 300.0
_transcript_cache = {}
_codex_index = (-1e9, {})


def claude_transcript(box_id):
    """Path of the transcript claude would resume for this launch id, or
    None. The live-id record is followed FIRST (one hop, like the
    supervisor): after a rotation — a clear, a compact or a resume — the
    launch id's transcript still exists, but it is the segment the session
    moved off."""
    ids = []
    live = read_live_id(box_id)
    if live and live != box_id:
        ids.append(live)
    ids.append(box_id)
    for sid in ids:
        # <projects>/<mangled cwd>/<id>.jsonl. The mangling is claude's, so
        # match on the id rather than recomputing the directory name; one
        # extra level covers a deeper layout (the supervisor's find allows
        # the same). The id is UUID-checked, so it carries no glob syntax.
        hits = glob.glob(os.path.join(CLAUDE_PROJECTS_DIR, "*", sid + ".jsonl"))
        hits += glob.glob(
            os.path.join(CLAUDE_PROJECTS_DIR, "*", "*", sid + ".jsonl")
        )
        newest = newest_file(hits)
        if newest:
            return newest
    return None


def codex_index():
    """box session id -> the codex rollout carrying its marker, for every
    rollout in the scan window.

    Built in ONE pass and shared by every codex session on the page: asking
    per session would re-read the same file heads once per row, and the
    expensive case is the session with NO rollout, which can only be
    answered by reading all of them. Newest first with setdefault, so a
    resumed session — which forks the rollout under a new name, keeping the
    marker — resolves to the fork still being written (the rule
    codex_rollout_uuid in the supervisor resumes by)."""
    global _codex_index
    now = time.monotonic()
    if now - _codex_index[0] < TRANSCRIPT_TTL:
        return _codex_index[1]
    index = {}
    for path in newest_first(CODEX_SESSIONS_DIR)[:CODEX_SCAN_MAX]:
        try:
            with open(path, "rb") as handle:
                head = handle.read(CODEX_HEAD_BYTES)
        except OSError:
            continue
        for match in CODEX_MARKER_RE.finditer(head):
            # Lower-cased on both sides: the marker carries whatever
            # sessions.json holds, and a UUID compares case-insensitively.
            index.setdefault(match.group(1).decode("ascii").lower(), path)
    _codex_index = (now, index)
    return index


def agy_transcript(box_id):
    """Path of the transcript agy would resume for this launch id, or None."""
    live = read_live_id(box_id)
    if not live:
        return None
    path = os.path.join(
        AGY_BRAIN_DIR, live, ".system_generated", "logs", "transcript.jsonl"
    )
    return path if os.path.isfile(path) else None


def session_state_path(name):
    """Path of one session's supervisor-owned state file (issue #282), or
    None for a name this daemon will not touch.

    The one place this daemon spells that path — the supervisor's
    session_state_file and `agent-box-session`'s accessor of the same name
    are the other two. The key is the session NAME for now, which is a label
    and not an identity (it is meant to become editable, and it is minted
    from a file that can be stale); the key it should grow into is one a
    harness mints (issue #284). Routing every reader and writer through here
    is what keeps that re-key to one function per program.

    SESSION_RE is the path-safety check as well as the naming rule: the name
    reaches a path join, and callers take it from sessions.json."""
    return (
        os.path.join(SESSION_STATE_DIR, name + ".json")
        if SESSION_RE.match(name or "")
        else None
    )


def read_launch_id(name):
    """The id this session was last LAUNCHED with, per the supervisor's own
    record, or None when it has never recorded one.

    Attempt the read and handle the miss: the file is absent for a session
    that has not spawned yet, and for one that last spawned before #282
    shipped — the caller falls back to the registry copy for both."""
    path = session_state_path(name)
    if path is None:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh).get("launchSessionId")
    except (OSError, ValueError, AttributeError):
        return None
    value = value if isinstance(value, str) else ""
    return value if UUID_RE.match(value) else None


def read_live_id(box_id):
    """The live session id the SessionStart hook recorded for this launch
    id, or None. Both ids are UUID-checked: box_id names the record file,
    and the value read back names a transcript."""
    if not UUID_RE.match(box_id or ""):
        return None
    try:
        with open(os.path.join(LIVE_ID_DIR, box_id), "r", encoding="utf-8") as fh:
            value = fh.read(64).strip()
    except OSError:
        return None
    return value if UUID_RE.match(value) else None


def newest_file(paths):
    """The most recently modified of `paths`, skipping what cannot be
    stat'ed (a transcript deleted between glob and stat)."""
    best = None
    best_mtime = None
    for path in paths:
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        if best_mtime is None or mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def newest_first(root):
    """Every .jsonl under `root`, most recently modified first. Codex nests
    its rollouts by date (sessions/YYYY/MM/DD/rollout-*.jsonl), so this
    walks rather than globbing a fixed depth."""
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, name)
            try:
                found.append((os.stat(path).st_mtime, path))
            except OSError:
                continue
    found.sort(reverse=True)
    return [path for _mtime, path in found]


def transcript_of(name, entry):
    """(path, size) of one session's transcript, or None when there is
    none to offer. `name` and `entry` are its key and record in
    sessions.json — the caller has already name-checked the session, and
    nothing here comes from the request.

    The launch id comes from the supervisor's own state file, falling back
    to the registry copy for a session that last spawned before #282 (and
    for the id `agent-box-session add` mints up front)."""
    if (entry or {}).get("agent") == "claude" and session_is_daemon(entry):
        # One Claude server owns several Claude-native conversations. The
        # agent-box launch id identifies the server pane, not any one of
        # those transcripts, so there is no honest single download target.
        return None
    box_id = read_launch_id(name) or str((entry or {}).get("boxSessionId") or "")
    if not UUID_RE.match(box_id):
        # Never spawned, or a hand-written record: no id, so no transcript
        # can be attributed to this session (and guessing would hand over
        # a sibling's conversation).
        return None
    agent = str((entry or {}).get("agent") or "")
    now = time.monotonic()
    cached = _transcript_cache.get(box_id)
    # A rotation (clear, compact, resume) moves a claude session to a new
    # transcript without touching the old one, so a remembered path is only
    # good while the live-id record it was found under is unchanged. One
    # small file read, cheaper than the glob it saves.
    live = read_live_id(box_id) if agent == "claude" else None
    if cached and cached[2] == live and now - cached[0] < (
            TRANSCRIPT_PATH_TTL if cached[1] else TRANSCRIPT_TTL):
        # A cache HIT does not refresh the stamp: renders can arrive faster
        # than the TTL (the live feed re-renders on every state change), and
        # a stamp pushed forward by each of them would pin the first answer
        # for as long as the page stays open.
        path = cached[1]
    else:
        if agent == "claude":
            path = claude_transcript(box_id)
        elif agent == "codex":
            path = codex_index().get(box_id.lower())
        elif agent == "agy":
            path = agy_transcript(box_id)
        else:
            # shell sessions have no conversation, and an agent whose
            # on-disk layout the box does not know is not worth a guess
            # (issue #80 adds one when opencode support lands).
            path = None
        if len(_transcript_cache) > 256:
            # Sessions come and go (dispatched hook-* sessions especially),
            # so the keyspace grows for the life of the daemon. Nothing here
            # is worth an eviction policy: drop the lot and re-resolve.
            _transcript_cache.clear()
        _transcript_cache[box_id] = (now, path, live)
    if not path:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    return path, info.st_size, info.st_mtime


def claude_custom_title(path):
    """The title a user gave a claude conversation with /rename, or from the
    desktop app (issue #935), or "". claude rewrites
    <projects>/<key>/<id>/custom-title.json on every rename (issue #587);
    `path` is that conversation's <id>.jsonl. Only the explicit title is
    read: the transcript's own custom-title lines are re-appended at each
    start and the AI-generated title changes by itself. The file holds one
    short object; the 64 KiB cap only bounds a corrupt or hostile file."""
    base = os.path.splitext(path)[0]
    try:
        with open(os.path.join(base, "custom-title.json"), "rb") as handle:
            record = json.loads(handle.read(65536))
    except (OSError, ValueError, RecursionError):
        return ""
    title = record.get("customTitle") if isinstance(record, dict) else None
    return " ".join(title.split()) if isinstance(title, str) else ""


def human_size(size):
    """Byte count for a tooltip or a file-drop listing: whole KB, then one
    decimal, since the point is only whether this is a short conversation
    or a long one -- or, in the drop, whether a download is worth waiting
    for."""
    if size < 1024:
        return "%d B" % size
    if size < 1024 * 1024:
        return "%d KB" % round(size / 1024)
    if size < 1024 * 1024 * 1024:
        return "%.1f MB" % (size / (1024 * 1024))
    return "%.1f GB" % (size / (1024 * 1024 * 1024))


# --- What conversation a row holds (issue #277) -----------------------
# A row showed four things: name, agent, working directory and state. None of
# them says what the conversation IS, so two claude rows under one project
# tree read identically — and gen_name mints names like "claude-5109" that
# mean nothing on their own. An operator downloaded one session's transcript
# while wanting another's. The file the row already resolves for its size
# answers it: what the conversation was asked first.
TOPIC_SCAN_BYTES = 256 * 1024   # a long first tool result can precede turn one
TOPIC_MAX = 72                  # a row is one line, not a paragraph
_topic_cache = {}


def elide(text, limit):
    """`text` cut to `limit`, on a word boundary when there is one, with an
    ellipsis so a truncated prompt does not read as a complete one."""
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,.;:-") + "\u2026"


def transcript_topic(path, size):
    """The opening user turn of a transcript, or "" when it has none yet.

    A found topic is cached for the life of the daemon: a transcript only ever
    grows, and its FIRST turn cannot change. NOT finding one is cached against
    the size instead, so the answer refreshes as the file grows (a session that
    has not been asked anything yet, or a codex rollout, whose records this
    does not model) without re-reading it on every render — and the live feed
    re-renders the panel on every session state change.
    """
    cached = _topic_cache.get(path)
    if cached and (cached[1] or cached[0] == size):
        return cached[1]
    try:
        with open(path, "rb") as handle:
            head = handle.read(TOPIC_SCAN_BYTES)
    except OSError:
        return ""
    topic = ""
    for line in head.splitlines():
        try:
            record = json.loads(line)
        except Exception:
            # The agent can be mid-write on the last line, and a codex rollout
            # carries records this does not model. Neither is worth a label.
            continue
        if not isinstance(record, dict) or record.get("isSidechain"):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        if record.get("type") != "user" and message.get("role") != "user":
            continue
        body = message.get("content")
        if isinstance(body, list):
            # Content blocks: keep the text ones, drop images and tool results.
            body = " ".join(
                part.get("text", "") for part in body if isinstance(part, dict)
            )
        if not isinstance(body, str):
            continue
        text = " ".join(body.split())
        # A clear opens the next segment with the slash command itself, wrapped
        # in the local-command caveat; the operator's own prompt follows it.
        if not text or "<local-command" in text or "<command-" in text:
            continue
        topic = elide(text, TOPIC_MAX)
        break
    if len(_topic_cache) > 256:
        # Same reasoning as _transcript_cache: the keyspace grows with every
        # session that ever ran, and nothing here is worth an eviction policy.
        _topic_cache.clear()
    _topic_cache[path] = (size, topic)
    return topic


def when_written(mtime):
    """Local "MM-DD HH:MM" for a tooltip. The operator is choosing between
    conversations from this week, so the day matters and the year does not."""
    return time.strftime("%m-%d %H:%M", time.localtime(mtime))


def download_name(session, path):
    """Filename the browser saves the transcript as: the SESSION's name
    first (the only handle the operator recognises), then the agent's own
    filename, whose id is what a bug report or a resume needs. Filtered to
    a conservative charset so the value cannot break out of the
    Content-Disposition quoting."""
    stem = os.path.basename(path)
    name = "%s-%s" % (session, stem)
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)[:200]


# --- Webhook subscriptions (issue #227) ------------------------------
# Which webhooks are live, for which session, was readable only through
# the MCP tools or the CLI — i.e. only from inside a session, and only
# for THAT session. This is the same view for the operator, plus the
# delete that a flood makes urgent.
#
# local-webhook scopes itself by $LOCAL_WEBHOOK_SESSION, and that is an
# input rather than an identity: setting it per invocation is how one
# process reads or edits another session's subscriptions. The daemon
# runs as the user who owns those files, so no privilege is involved.
#
# Everything goes through the script's own CLI. The filter format is not
# this daemon's contract to keep: TTL stamps, the atomic replace and the
# in-process lock all live upstream, and a second writer here would be a
# second implementation of them.
_webhook_error_at = -1e9   # monotonic stamp of the last logged CLI failure


def webhook_key(name):
    """$LOCAL_WEBHOOK_SESSION for one session — what the supervisor puts
    in that session's tmux environment, so it names the same filter file
    the session itself writes. `name` empty means "no session": the user
    key, which owns no session filter and is used only to read the shared
    dispatch list."""
    return ("%s-%s" % (USER, name)) if name else USER


def webhook_state_dir():
    """Where the filter files live. AGENT_BOX_WEBHOOK_STATE_DIR is the
    module's answer and is set whenever a receiver exists; the rest is for
    a dev run, or for a box whose receiver was turned off after sessions
    had already left files behind."""
    return (
        WEBHOOK_STATE_DIR
        or os.environ.get("LOCAL_WEBHOOK_STATE_DIR")
        or os.path.join(HOME_DIR, ".local", "state", "local-webhook")
    )


def webhook_sources():
    """Which senders are set up: (default source, sorted names).

    Read straight from the receiver's sources.json rather than through a
    CLI, because this is not webhook.py's subscription format — it is the
    small file `agent-box-webhook setup` writes, and the only thing wanted
    here is which per-source paths exist to paste into a sender. The
    secret is deliberately not read: it lives in its own 0600 file, it is
    printed once by `setup`, and a page that echoed it would turn a
    browser tab into a place credentials leak from.

    No file (or an unreadable one) means no secret has been minted yet,
    which is exactly the state in which the endpoint rejects everything.
    """
    try:
        with open(os.path.join(webhook_state_dir(), "sources.json"),
                  encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return "", []
    if not isinstance(data, dict):
        return "", []
    sources = data.get("sources")
    names = sorted(sources) if isinstance(sources, dict) else []
    default = data.get("defaultSource")
    return (default if isinstance(default, str) else ""), names


def webhook_secret(source):
    """One source's HMAC secret, or "" if there is none to read.

    Same resolution as the CLI's own `secret_of`: `secretFile` (relative
    names are inside the state dir), else an inline `secret`. Duplicated
    here rather than shelled out to because `agent-box-webhook` is not on
    this daemon's PATH — it is the agent's CLI, in the agent's profile,
    and putting it there to read one file would widen what the web
    daemon can run for no gain.

    Why the page serves this at all: registering a webhook needs the URL
    AND the secret, and the operator doing it has a browser, not a shell.
    It is no new exposure — the same login already opens a terminal on
    this box, where the file is one `cat` away, and `agent-box-webhook
    setup` re-prints it on demand. It is fetched on click and never
    rendered into the page, so it stays out of screenshots, out of the
    live feed's DOM swaps, and out of the HTML the browser keeps.
    """
    if not source:
        return ""
    state = webhook_state_dir()
    try:
        with open(os.path.join(state, "sources.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        entry = (data.get("sources") or {}).get(source) or {}
    except (OSError, ValueError, AttributeError):
        return ""
    if not isinstance(entry, dict):
        return ""
    path = entry.get("secretFile")
    if isinstance(path, str) and path:
        if not os.path.isabs(path):
            path = os.path.join(state, path)
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""
    inline = entry.get("secret")
    return inline.strip() if isinstance(inline, str) else ""


def webhook_secret_path(source):
    """The file a source's secret lives in, or "" if the page must not
    write it.

    Only the shape `agent-box-webhook setup` produces is rotatable from
    here: an entry with a `secretFile` inside the state dir, and no inline
    `secret` (which the receiver prefers over the file, so rotating the
    file under one would change nothing and claim it had). Anything else
    is a hand-written source, and editing sources.json is the CLI's job —
    it owns that format, with jq, in one place. The page refuses and says
    which command to run instead.
    """
    if not SOURCE_RE.match(source or ""):
        return ""
    state = webhook_state_dir()
    try:
        with open(os.path.join(state, "sources.json"), encoding="utf-8") as fh:
            entry = ((json.load(fh).get("sources") or {}).get(source) or {})
    except (OSError, ValueError, AttributeError):
        return ""
    if not isinstance(entry, dict) or entry.get("secret"):
        return ""
    path = entry.get("secretFile")
    if not isinstance(path, str) or not path:
        return ""
    full = os.path.realpath(path if os.path.isabs(path)
                            else os.path.join(state, path))
    # The path comes out of a file the user owns, so this is not a
    # privilege boundary — it is a bound on what a web POST can overwrite:
    # this source's own secret inside the state dir, nothing else.
    if os.path.dirname(full) != os.path.realpath(state):
        return ""
    return full


def webhook_rotate(source):
    """Mint a new secret for one source. True if it was replaced.

    Same 32 hex characters `agent-box-webhook setup` mints, from the same
    kernel CSPRNG, written 0600 through a tempfile in the same directory
    so a delivery mid-read never sees half a secret.

    A HARD cutover, deliberately: the receiver verifies against exactly
    one secret per source, so a delivery still signed with the old value
    is rejected from here on, and GitHub does not retry — the banner and
    the button's confirm say so, because an overlap is not ours to
    invent (defangdevs/local-channels#49).
    """
    path = webhook_secret_path(source)
    if not path:
        return False
    secret = secrets.token_hex(16)
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                   prefix=".secret.")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(secret)
            os.replace(tmp, path)
        except OSError:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise
    except OSError as exc:
        sys.stderr.write("webhook: rotate %s: %s\n" % (source, exc))
        return False
    return True


def prune_filter(name):
    """Drop one session's webhook filter file — the same cleanup
    'agent-box-session rm' does (#229). webhook.py reads
    filter.<LOCAL_WEBHOOK_SESSION>.json and the supervisor sets that to
    "<user>-<session>". True when a file was there to remove.

    Two callers, and they mean different things by it. Deleting a session
    prunes the file it leaves behind, which would otherwise go on claiming
    its topics. The panel's Unsubscribe all / Clear removes the file of a
    session that is still listed, unsubscribing it from everything at once:
    the only reachable cleanup for a filter that is broken, muted, or
    merely empty, since the CLI's verbs all take a topic that a file in
    those states does not have. Safe since local-webhook 0.13.0 — a
    session with no filter file receives nothing, so the worst case is
    subscribing again."""
    if not SESSION_RE.match(name):
        return False
    # A remote-controlled Codex task records which app task owns this
    # filter. Clear both together so a reused session name cannot inherit it.
    wake = os.path.join(CODEX_WAKE_DIR, webhook_key(name))
    with contextlib.suppress(OSError):
        os.remove(wake)
    try:
        os.remove(os.path.join(webhook_state_dir(), "filter.%s.json" % webhook_key(name)))
    except OSError:
        return False   # never existed (never subscribed), or already gone
    return True


class ProbeCache:
    """Results of the slow CLI probes behind the full settings page.

    Opening the page forked the webhook CLI once per session (a 7k-line
    script: about 0.15s each, one after the other) and the email CLI once
    (about 0.25s), which made 1s of a 1s render and 3-5s when the box was
    cold. Each probe only reads a few files, so its answer is reusable for
    as long as those files have not changed:

      * the entry is tied to a SIGNATURE of the files the probe reads, so a
        subscribe, an unsubscribe or an address change shows on the very
        next render. Nothing here waits for a timer to see a change.
      * what the files do not say is time: the CLI prints "5m ago" and
        "expires in 40m". An entry younger than FRESH is served as is. An
        older one with the same signature is served too, up to MAX_STALE,
        while ONE background refresh replaces it. Past that, or on any
        signature change, the caller waits for a new answer.
      * at most one probe per name runs at a time, so a page load and a
        live-feed refresh that arrive together share one fork.

    A failed probe (None) is never kept. Values are strings: callers parse
    them again, so none of them can mutate what the next one reads.
    """

    FRESH = 30.0
    MAX_STALE = 300.0
    LIMIT = 256

    def __init__(self, workers=4):
        self._entries = {}
        self._failed = {}
        self._locks = {}
        self._refreshing = set()
        self._guard = threading.Lock()
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="probe")
        # Background refreshes get their own workers: a render that is
        # served from the cache must never queue behind them.
        self._refresh_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="refresh")

    @staticmethod
    def signature(paths):
        out = []
        for path in paths:
            try:
                info = os.stat(path)
                out.append((info.st_mtime_ns, info.st_size, info.st_ino))
            except OSError:
                out.append(None)
        return tuple(out)

    def _lock_for(self, name):
        with self._guard:
            return self._locks.setdefault(name, threading.Lock())

    def _lookup(self, name, sig, now):
        """(value, age) of a usable entry, or None."""
        with self._guard:
            entry = self._entries.get(name)
        if entry is None or entry[0] != sig:
            return None
        return entry[2], now - entry[1]

    def _compute(self, name, paths, compute):
        entered = time.monotonic()
        with self._lock_for(name):
            sig = self.signature(paths)
            found = self._lookup(name, sig, time.monotonic())
            if found is not None and found[1] < self.FRESH:
                return found[0]
            # A request that waited on this lock reuses a failed probe that
            # just finished for the same inputs, instead of running its own
            # (a 10 s CLI timeout would otherwise stack per waiter). Only
            # the in-flight window: the next request starts a fresh probe.
            failed = self._failed.get(name)
            if (failed is not None and failed[0] == sig
                    and failed[1] >= entered):
                return None
            value = compute()
            if value is None:
                with self._guard:
                    self._failed[name] = (sig, time.monotonic())
                    # Same bound as _entries: short-lived sessions that fail
                    # must not leave a record behind forever.
                    while len(self._failed) > self.LIMIT:
                        del self._failed[min(
                            self._failed, key=lambda k: self._failed[k][1])]
            else:
                with self._guard:
                    self._failed.pop(name, None)
                    self._entries[name] = (sig, time.monotonic(), value)
                    # Hook sessions come and go all day, each with a key.
                    while len(self._entries) > self.LIMIT:
                        del self._entries[min(
                            self._entries, key=lambda k: self._entries[k][1])]
            return value

    def _refresh(self, name, paths, compute):
        try:
            self._compute(name, paths, compute)
        finally:
            with self._guard:
                self._refreshing.discard(name)

    def get(self, name, paths, compute):
        sig = self.signature(paths)
        found = self._lookup(name, sig, time.monotonic())
        if found is not None:
            value, age = found
            if age < self.FRESH:
                return value
            if age < self.MAX_STALE:
                with self._guard:
                    start = name not in self._refreshing
                    if start:
                        self._refreshing.add(name)
                if start:
                    try:
                        self._refresh_pool.submit(
                            self._refresh, name, paths, compute)
                    except RuntimeError:
                        with self._guard:
                            self._refreshing.discard(name)
                return value
        return self._compute(name, paths, compute)

    def forget(self, name):
        with self._guard:
            self._entries.pop(name, None)
            self._failed.pop(name, None)

    def prefetch(self, name, paths, compute):
        """Start a probe without waiting, so it overlaps others. The later
        get() for the same name joins it instead of forking again."""
        try:
            self._pool.submit(self.get, name, paths, compute)
        except RuntimeError:
            pass

    def map(self, function, items):
        """function over items, in order, concurrently."""
        futures = [self._pool.submit(function, item) for item in items]
        return [future.result() for future in futures]


PROBES = ProbeCache()


def webhook_cli(key, args):
    """Run the pinned webhook.py CLI scoped to one session key.

    Returns the completed process, or None if it could not run. PORT=0
    keeps this a pure state-file client: a CLI invocation must never bind
    the ingress the receiver daemon owns.
    """
    env = dict(os.environ)
    env["LOCAL_WEBHOOK_STATE_DIR"] = WEBHOOK_STATE_DIR
    env["LOCAL_WEBHOOK_SESSION"] = key
    env["LOCAL_WEBHOOK_PORT"] = "0"
    try:
        return subprocess.run(
            [WEBHOOK_PYTHON, WEBHOOK_SCRIPT] + list(args),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Same rate limit as tmux(): a page render forks one of these per
        # session, so a permanently broken pin must not fill the journal.
        global _webhook_error_at
        now = time.monotonic()
        if now - _webhook_error_at > 60:
            _webhook_error_at = now
            sys.stderr.write("webhook: %s\n" % exc)
        return None


def webhook_subscriptions(key):
    """The `subscriptions` view for one session key ({} on any problem).

    Carries the session's own topics plus the shared dispatch list, each
    entry already rendered with its note and expiry, plus filterState:
    why the topic list looks the way it does (local-webhook 0.13.0).
    """
    shared = key == webhook_key("")
    text = PROBES.get("webhook:" + key, webhook_state_files(key, shared),
                      lambda: webhook_subscriptions_text(key))
    if text is None:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    if not shared:
        # This entry is not tied to the dispatch file, so the list it
        # carries may be out of date. The user key's entry is the one that
        # is, and the only one anything reads the standing watches from.
        data.pop("dispatch", None)
    return data


def webhook_state_files(key, shared=False):
    """The files a `subscriptions` view is a function of: the session's own
    filter and the two small files that say which sources and which default
    branch a topic is read against, plus, for the one probe that reports the
    standing watches (`shared`), the dispatch list they live in. Keeping that
    file out of the others means a change to a watch costs one fork, not one
    per session."""
    base = webhook_state_dir()
    names = ["filter.%s.json" % key, "sources.json", "default-branch.json"]
    if shared:
        names.append("filter.dispatch.json")
    return [os.path.join(base, name) for name in names]


def webhook_subscriptions_text(key):
    """The CLI's `subscriptions` JSON for one key, or None when it did not
    answer with something that parses to an object."""
    proc = webhook_cli(key, ["subscriptions"])
    if proc is None or proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return proc.stdout if isinstance(data, dict) else None


def webhook_unsubscribe(key, topic, dispatch, watch_name=""):
    """Drop one topic. True when the CLI reported success."""
    args = ["unsubscribe", topic, "--name", watch_name]
    if dispatch:
        args += ["--deliver-to", "subagent"]
    proc = webhook_cli(key, args)
    return proc is not None and proc.returncode == 0


WATCH_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
WATCH_EVENTS = {
    "issues": ("New or reopened issues", {"all": [
        {"path": "event", "in": ["issues"]},
        {"path": "action", "in": ["opened", "reopened"]}]}),
    "pulls": ("New or reopened pull requests", {"all": [
        {"path": "event", "in": ["pull_request"]},
        {"path": "action", "in": ["opened", "reopened"]}]}),
    "reviews": ("Submitted pull request reviews", {"all": [
        {"path": "event", "in": ["pull_request_review"]},
        {"path": "action", "in": ["submitted"]}]}),
    "ci": ("Failed CI or deployments", {"any": [
        {"path": path, "in": ["failure", "timed_out", "action_required",
                              "startup_failure", "stale", "error"]}
        for path in ("workflow_run.conclusion", "workflow_job.conclusion",
                     "check_run.conclusion", "check_suite.conclusion",
                     "deployment_status.state", "state")]}),
}


def webhook_save(form):
    """Use the upstream validator and locked writer, never edit filters here.

    An unnamed watch may be governed by host policy. Its editor changes only
    the profile; named rules own their predicates independently of that policy.
    """
    topic = form.get("topic", [""])[0].strip()
    name = form.get("watch_name", [""])[0]
    profile = form.get("profile", [""])[0].strip()
    mode = form.get("mode", [""])[0]
    if not TOPIC_RE.fullmatch(topic) or topic.startswith("-"):
        return False
    if name and not WATCH_NAME_RE.fullmatch(name):
        return False
    if topic.lower().startswith("email:") and name == "email-address":
        return False
    if profile and (not PROFILE_NAME_RE.fullmatch(profile)
                    or profile not in read_profiles()):
        return False
    if mode not in ("create", "edit", "profile"):
        return False
    if (mode == "profile") != (not name):
        return False
    topic = topic if ":" in topic else "github:" + topic
    watches = webhook_entries(webhook_subscriptions(webhook_key("")), True)
    existing = next((e for e in watches if e.get("topic", "").lower() == topic.lower()
                     and e.get("name", "") == name), None)
    exists = existing is not None
    if (mode == "create" and exists) or (mode != "create" and not exists):
        return False
    config = dict((existing or {}).get("spawnConfig") or {})
    if profile:
        config["profile"] = profile
    else:
        config.pop("profile", None)
    args = ["subscribe", topic, "--deliver-to", "subagent", "--name", name,
            "--no-spawn-config"]
    for key, value in config.items():
        args += ["--spawn-config", key + "=" + value]
    if mode != "profile":
        preset = form.get("events", [""])[0]
        try:
            include = (WATCH_EVENTS[preset][1] if preset in WATCH_EVENTS
                       else json.loads(form.get("include", [""])[0])
                       if preset == "custom" else None)
            exclude = json.loads(form.get("exclude", [""])[0] or "{}")
        except (ValueError, RecursionError):
            return False
        if not isinstance(include, dict) or not include or not isinstance(exclude, dict):
            return False
        args += ["--include", json.dumps(include), "--exclude", json.dumps(exclude),
                 "--note", form.get("note", [""])[0].strip()]
    proc = webhook_cli(webhook_key(""), args)
    return proc is not None and proc.returncode == 0


def render_watch_editor(entry=None):
    creating = entry is None
    entry = entry or {}
    name = str(entry.get("name") or "")
    topic = str(entry.get("topic") or "")
    mode = "create" if creating else "edit" if name else "profile"
    esc = html.escape
    profile = (entry.get("spawnConfig") or {}).get("profile", "")
    profiles = read_profiles()
    choices = ["", *profiles]
    if profile and profile not in profiles:
        choices.append(profile)
    options = "".join(
        '<option value="%s"%s>%s</option>' % (
            esc(p), " selected" if p == profile else "",
            esc(p + (" (missing)" if p and p not in profiles else ""))
            if p else "Use box default profile") for p in choices)
    fields = (
        '<input type="hidden" name="mode" value="%s">' % mode
        + ('<label>Repository or topic<input name="topic" required maxlength="128" '
           'placeholder="owner/repo"></label>' if creating else
           '<input type="hidden" name="topic" value="%s">' % esc(topic))
        + ('<label>Rule name<input name="watch_name" required maxlength="64" '
           'pattern="[A-Za-z0-9._\\-]+" placeholder="issue-triage"></label>' if creating else
           '<input type="hidden" name="watch_name" value="%s">' % esc(name))
        + '<label>Profile<select name="profile">%s</select></label>' % options)
    if mode != "profile":
        selected = "issues" if creating else next(
            (key for key, (_label, rule) in WATCH_EVENTS.items()
             if rule == entry.get("include")), "custom")
        event_options = "".join('<option value="%s"%s>%s</option>' % (
            key, " selected" if key == selected else "", value[0])
            for key, value in WATCH_EVENTS.items())
        event_options += '<option value="custom"%s>Custom (advanced filters)</option>' % (
            " selected" if selected == "custom" else "")
        fields += (
            '<label>Events<select name="events">%s</select></label>' % event_options
            + '<details%s><summary>Advanced event filters</summary>' % (
                " open" if selected == "custom" or entry.get("exclude") else "")
            + '<label>Custom event predicate (JSON; used only for Custom events)'
            '<textarea name="include" rows="4">%s</textarea></label>' % esc(
                json.dumps(entry.get("include") or {}, indent=2))
            + '<label>Exclude matching events (optional JSON predicate)'
            '<textarea name="exclude" rows="2">%s</textarea></label>' % esc(
                json.dumps(entry.get("exclude") or {}, indent=2))
            + '</details><label>Instructions for the spawned session'
            '<input name="note" maxlength="300" value="%s"></label>' % esc(
                str(entry.get("note") or "")))
    else:
        fields += ('<p class="note">This unnamed rule keeps its existing event policy. '
                   'Add a named rule to choose different events.</p>')
    wrapper = ('<div id="watch-editor" class="editor watch-editor">' if creating else
               '<details class="watch-editor" data-fold="watch-editor-%s-%s">'
               '<summary>Edit rule</summary>' % (esc(topic), esc(name)))
    return (
        wrapper + '<form method="post" action="%s/webhooks/save">'
        '%s<p class="note">The first matching rule in the list wins. '
        'Choose events that do not overlap with earlier rules, including wildcard rules. '
        'Existing sessions that claimed the work still receive it.</p>'
        '<button class="btn" type="submit">Save rule</button></form>%s'
        % (esc(BASE), fields, "</div>" if creating else "</details>"))


def hook_args_stamp():
    """(mtime_ns, size) of the env file, the profiles directory and the
    dispatch filter file.

    Part of hook_preamble's cache key. The dispatch script reports the
    hook-session arguments that file can override (#292), so its output is
    no longer a function of (topic, note) alone: an `agent-box-session env
    set` between two renders changes which model the page should show, and
    a cached answer would keep naming the old one for the life of the
    daemon. One stat per render is cheap; the fork it guards is not.

    The profiles directory is stamped for the same reason (#321): the report
    names the agent profile AGENT_BOX_HOOK_PROFILE picks, and whether that
    profile still exists decides whether the watch uses it at all. Creating
    or removing one does not touch the env file, and every write goes through
    a rename inside this directory, so its mtime moves on both.

    The dispatch filter file joins them because a watch can now name its own
    profile (spawnConfig.profile, issue #321): the report reads that file, so
    re-subscribing a watch with a different --profile has to re-render. Every
    write to it is an atomic rename, so the mtime moves.
    """
    stamps = []
    for path in (ENV_FILE, PROFILES_DIR, os.path.join(webhook_state_dir(), "filter.dispatch.json")):
        try:
            info = os.stat(path)
        except OSError:
            stamps.append(None)
        else:
            stamps.append((info.st_mtime_ns, info.st_size))
    return tuple(stamps)


@functools.lru_cache(maxsize=64)
def hook_preamble(topic, note, stamp, watch_name=""):
    """What a match on this standing watch launches: the launch command,
    then the prompt the new session is given.

    Rendered by the dispatch script itself (--preamble), for the same
    reason the panel shells out to webhook.py for everything else: the
    text belongs to the thing that sends it. A copy here would drift, and
    a prompt the box no longer sends is worse than no prompt at all.

    `stamp` is hook_args_stamp() — not read here, only keyed on, so a
    changed env file renders fresh instead of serving the old model. For a
    given (topic, note, stamp) the answer is deterministic, so the
    per-second live feed re-render still costs one fork per watch per
    edit. "" when the module wired no command or the script failed — the
    caller then falls back to printing the note.
    """
    if not HOOK_SPAWN_CMD:
        return ""
    try:
        proc = subprocess.run(
            [HOOK_SPAWN_CMD, "--preamble", topic, note, watch_name],
            # The script reads the dispatch file to find THIS watch's own
            # profile (#321); under socket activation nothing else puts the
            # state dir in this daemon's environment.
            env=dict(os.environ, LOCAL_WEBHOOK_STATE_DIR=webhook_state_dir()),
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write("webhook: preamble: %s\n" % exc)
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


@functools.lru_cache(maxsize=64)
def hook_resolved_profile(topic, note, stamp, watch_name=""):
    """(profile, missing) for this standing watch, right now - profile is ""
    when nothing resolves (a match starts the box default agent), missing is
    a tuple of every named-but-unusable profile that was tried and passed
    over, most specific first.

    A bare answer, not prose: hook_preamble's --preamble text answers the
    same question for a human reading the fold, but a caller that wants to
    badge a watch's row or warn a profile delete out from under a live watch
    (#582) needs the NAME alone, and scraping it out of a sentence would
    break every time the wording does. Same cache key as hook_preamble, for
    the same reason - a changed env file or profiles directory has to
    re-render both.
    """
    if not HOOK_SPAWN_CMD:
        return ("", ())
    try:
        proc = subprocess.run(
            [HOOK_SPAWN_CMD, "--resolved-profile", topic, note, watch_name],
            env=dict(os.environ, LOCAL_WEBHOOK_STATE_DIR=webhook_state_dir()),
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write("webhook: resolved-profile: %s\n" % exc)
        return ("", ())
    if proc.returncode != 0:
        return ("", ())
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return ("", ())
    if not isinstance(data, dict):
        return ("", ())
    profile = data.get("profile")
    missing = data.get("missing")
    return (
        profile if isinstance(profile, str) else "",
        tuple(m for m in missing if isinstance(m, str))
        if isinstance(missing, list) else (),
    )


def profile_usage(watches):
    """profile name -> sorted topics whose standing watch resolves to it
    right now, explicitly or via the box-wide AGENT_BOX_HOOK_PROFILE
    fallback (#582). What `agent-box-profile rm`/the delete route never
    checked: a profile deleted out from under a live watch does not stop
    that watch, it just changes which worker future events start - silently,
    and possibly onto a more expensive one than whoever deleted it expected.

    Reuses hook_resolved_profile's own cache, so a page that already renders
    the watch list (which looks up the same answer per row) pays for this
    once per (topic, note, stamp), not twice.
    """
    stamp = hook_args_stamp()
    usage = {}
    for entry in watches:
        topic = str(entry.get("topic") or "")
        if not topic:
            continue
        note = str(entry.get("note") or "")
        profile, _missing = hook_resolved_profile(topic, note, stamp, str(entry.get("name") or ""))
        if profile:
            usage.setdefault(profile, []).append(
                topic + (" / " + entry["name"] if entry.get("name") else ""))
    return {name: sorted(topics) for name, topics in usage.items()}


def webhook_entries(data, dispatch):
    """The topic entries of a `subscriptions` payload, session or
    dispatch side, as a list of dicts."""
    block = data.get("dispatch") if dispatch else data
    if not isinstance(block, dict):
        return []
    topics = block.get("topics")
    return [t for t in topics if isinstance(t, dict)] if isinstance(topics, list) else []


def webhook_view():
    """What the page renders: each session's own subscriptions, keyed by
    session name so the Sessions panel can fold them into that session's
    row, plus the standing watches, which belong to no session and get a
    panel of their own.

    A session with no topics receives nothing, whatever put it in that
    state — since local-webhook 0.13.0 there is no longer a way to be
    subscribed to everything by accident. What still differs is WHY, and
    an operator reading the row wants that:
      listening  topics, listed
      empty      subscribed once, then unsubscribed from everything
      absent     no filter file — this session has never subscribed
      invalid    a filter file that does not parse (a botched edit)
      off        enabled:false, so nothing is delivered whatever it lists
    """
    names = sorted(n for n in read_sessions() if SESSION_RE.match(n))
    sessions = {}
    # Each probe is a fork of its own, and only a changed or aged one is
    # actually run: do them side by side rather than one after the other.
    # The standing watches are shared and outlive every session, so they are
    # read once, under the user key, whatever the sessions answer.
    keys = [webhook_key("")] + [webhook_key(n) for n in names]
    answers = PROBES.map(webhook_subscriptions, keys)
    # An empty answer is a failed probe, not an empty list: say so, so the
    # page does not claim there are no watches.
    watches = webhook_entries(answers[0], dispatch=True) if answers[0] else None
    for name, data in zip(names, answers[1:]):
        topics = webhook_entries(data, dispatch=False)
        if not data:
            state = "unknown"
        elif data.get("enabled") is False:
            # The muted-everything flag. No tool writes it yet
            # (local-channels#23), but the fan-out honours it, so a
            # session carrying it is not listening whatever it lists.
            state = "off"
        elif topics:
            state = "listening"
        else:
            # Empty for one of several reasons; take upstream's own word for
            # which rather than restating the filter format here. "ok" means
            # a real, parseable topic list that is simply empty, and
            # "unconfigured" a file with no topics key at all — nothing is
            # delivered either way, so they share a row label.
            state = str(data.get("filterState") or "")
            state = state if state in ("absent", "invalid") else "empty"
        sessions[name] = {
            "name": name,
            "key": webhook_key(name),
            "state": state,
            "topics": topics,
            # Is there a filter file to remove? Every state but "absent"
            # has one; "unknown" means the CLI did not answer, so nothing
            # here can be said about it either way.
            "file": state not in ("absent", "unknown"),
        }
    return sessions, watches


# --- Guided sign-in (issues #207, #208, #313) ------------------------
# Onboarding used to mean finding the right terminal tab, reading a
# wrapped OSC-8 link out of a TUI, and pasting a code into a prompt that
# echoes nothing — and, for GitHub, leaving the box entirely to mint a
# token by hand. These cards remove that walk WITHOUT reimplementing any
# of it: every flow here is the vendor's own sign-in command
# (`claude auth login`, `codex login --device-auth`, `gh auth login
# --web`), run in a tmux session the user never has to find.
#
# The daemon reads the URL off that pane, renders it as a real link,
# types the code back in, and then asks the CLI ITSELF whether it is
# signed in (`claude auth status` answers JSON; the others answer a
# line). So no OAuth endpoint, client id, PKCE verifier or token ever
# lives here: the credential is written by the CLI to ~/.claude,
# ~/.codex or ~/.config/gh, exactly as it would have been from the
# terminal. Setting GH_TOKEN or ANTHROPIC_API_KEY by hand under
# Environment secrets keeps working, and keeps winning — every one of
# these CLIs prefers its environment variable over its stored
# credential, so the manual path stays the override it always was.
#
# Nothing in here is persisted by the daemon: the tmux session IS the
# state. That is why a card can be reconstructed after a reload, a
# daemon restart or from a second browser tab.
CONNECT_PREFIX = "_connect-"
# A pane this wide keeps a sign-in URL on ONE unwrapped line, so
# capture-pane reads it whole (the wrapped-URL problem the README
# documents for the terminal flow simply cannot happen here).
CONNECT_COLS = 512
CONNECT_ROWS = 40
# Device/user codes live 15 minutes; an abandoned pane is reaped at the
# same age rather than lingering with a code that can no longer work.
CONNECT_TTL = 900
# How long the pane stays after the CLI exits: its last screen is the
# only diagnostic a failed flow has.
CONNECT_LINGER = 60
# Claude Code's prompt treats one large stdin chunk as a PASTE and
# absorbs a trailing carriage return, so a real ~100-character code
# never submits when Enter rides along in the same write. Send Enter as
# a separate keypress after a settle delay (this exact failure is
# documented in raphaeltm/simple-agent-manager's setup-token driver).
CONNECT_ENTER_DELAY = 1.0
CONNECT_STATUS_TTL = 5.0
CONNECT_EXIT_RE = re.compile(r"\[agent-box\] exit=(\d+)")
CONNECT_URL_RE = re.compile(r"https://[^\s<>'\"`]+")
# The one-time code a device flow displays IN the pane (gh, codex).
# Claude's flow shows no code here — the user copies it from the browser.
#
# Matched by SHAPE, not by proximity to the word "code": hyphen-joined
# groups of upper-case alphanumerics, which is what both real CLIs print
# ("EC7A-D4B8" for gh, "56D0-6G7MP" for codex). Anchoring on the word
# instead read the codex card's prose back at the user — its first line
# is "…sign in with ChatGPT using device code authorization:", so
# "code authorization" rendered as the code AUTHORIZATION, while the real
# code, printed two lines further down under "Enter this one-time code",
# was never matched at all. Case-sensitive, and a hyphen is required, so
# ordinary words cannot pose as a code.
CONNECT_CODE_RE = re.compile(r"\b([0-9A-Z]{3,8}(?:-[0-9A-Z]{3,8}){1,3})\b")
# Upper-case hyphenated words these CLIs print that are NOT codes.
# Rendering one as if it were would send the user to the device page with
# a word to type.
CONNECT_PROSE = frozenset(("HERE", "NONE", "NULL", "TRUE", "FALSE",
                           "PROMPTED", "ABOVE", "BELOW", "ONE-TIME",
                           "SIGN-IN", "DEVICE-AUTH", "READ-ONLY"))
# What the user may paste back. Printable, no whitespace, bounded: the
# value is typed into a tmux pane as literal keys, never into a shell.
CONNECT_CODE_MAX = 512
CONNECT_CODE_OK = re.compile(r"^[\x21-\x7e]{4,%d}$" % CONNECT_CODE_MAX)
# Redaction for the one place pane text reaches the browser (the error
# line of a failed flow). These CLIs do not print credentials on the
# paths we drive, so this is a belt-and-braces guard, not the plan.
CONNECT_SECRET_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9._-]+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+)"
)
CONNECT_ERROR_MAX = 240
# Pane lines that are never the diagnosis: the instructions, and the echo
# of the prompt the code was typed into (which carries the code itself —
# the user's own value, but not something to render back at them).
CONNECT_NOISE_RE = re.compile(
    r"(paste code|browser did|opening browser|press enter|first copy|"
    r"visit:|sign in)", re.IGNORECASE
)
# What a CLI's own complaint looks like, so the tail names the cause
# instead of whatever happened to be printed last.
CONNECT_BLAME_RE = re.compile(
    r"(error|failed|failure|denied|invalid|expired|refus|unable|cannot)",
    re.IGNORECASE
)

# Which CLI each card drives, as "<id>=<absolute binary>" pairs
# (AGENT_BOX_CONNECT_BINS, same convention as AGENT_BOX_AGENT_BINS).
# Absolute paths, not $PATH: this daemon's unit deliberately carries no
# agent PATH, and naming the binary also lets a VM test point an id at a
# stub. A flow whose id is absent here has no card.
# Where a card fetches its CLI from when the box does not ship it (issue
# #416) — the same pinned source the supervisor's lazy harness install
# uses, so a box that fetches claude from a session and gh from a card
# lands on one nixpkgs, not two. Empty disables the install offer rather
# than guessing at a channel.
CONNECT_NIXPKGS = os.environ.get("AGENT_BOX_NIXPKGS", "")
# The NixOS module PINS nix as a store path because it has one; a native
# box cannot, since resolving one at apply time would bake the building
# host's store path into a generated file and break on the next nix
# upgrade (bin/agentbox says so where it declines to set this). So the pin
# is optional and connect_nix_bin() resolves it at USE instead, the way
# lib/agents.sh already does for the supervisor's own lazy install.
CONNECT_NIX_PIN = os.environ.get("AGENT_BOX_NIX_BIN") or ""
# Where to look when nothing pinned it. A MULTI-USER nix install puts the
# binary in the default profile, which is on no PATH this daemon or its
# panes carry; a single-user install puts it in the user profile, which is
# on the pane's. Both layouts have to be covered by path, not by PATH.
CONNECT_NIX_FALLBACKS = (
    "/nix/var/nix/profiles/default/bin/nix",
    "~/.nix-profile/bin/nix",
)

# Where connect_flock_bin looks after the pane PATH (issue #1182). The
# daemon's own PATH carries no util-linux on NixOS, so name the system
# locations; tests replace the tuple with a stub.
CONNECT_FLOCK_FALLBACKS = (
    "/run/current-system/sw/bin/flock",
    "/usr/bin/flock",
    "/bin/flock",
    "/nix/var/nix/profiles/default/bin/flock",
)

CONNECT_BINS = {}
for _pair in os.environ.get("AGENT_BOX_CONNECT_BINS", "").split():
    if "=" in _pair:
        _flow_id, _flow_bin = _pair.split("=", 1)
        if _flow_id and _flow_bin:
            CONNECT_BINS[_flow_id] = _flow_bin

# The OTHER way a card can fetch its CLI: a pinned Nix expression file, as
# "<id>=<absolute path>" pairs (AGENT_BOX_CONNECT_EXPRS, same convention as
# CONNECT_BINS above). For a CLI that is IN nixpkgs, `attr` is the whole
# story and this is empty; this exists for one that is not, which today
# means defang (issue #461) and tomorrow whatever else #449's list grows
# that nixpkgs does not carry.
#
# It is a path rather than an inline expression because both backends
# already have somewhere to put a file that must not drift: the module
# writes it to the store, and the runtime profile ships it under
# share/agent-box/. One file, one set of pins, both backends.
CONNECT_EXPRS = {}
for _pair in os.environ.get("AGENT_BOX_CONNECT_EXPRS", "").split():
    if "=" in _pair:
        _flow_id, _flow_expr = _pair.split("=", 1)
        if _flow_id and _flow_expr:
            CONNECT_EXPRS[_flow_id] = _flow_expr


def parse_claude_status(proc):
    """`claude auth status` answers JSON — the one structured signal in
    the set, so success is never a guess about rendered prose.

    It reports "loggedIn" for an environment key too, and for ANY value of
    one: a stale ANTHROPIC_API_KEY answers `{"loggedIn": true,
    "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}` without
    the key ever being tried. The card cannot validate it — nothing local
    can — so it names the source instead of implying a checked account.
    """
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return (False, "")
    if not isinstance(data, dict) or not data.get("loggedIn"):
        return (False, "")
    source = str(data.get("apiKeySource") or "")
    if source and source != "none":
        return (True, "using " + source)
    who = str(data.get("email")
              or data.get("orgName")
              or data.get("authMethod")
              or "signed in")
    plan = str(data.get("subscriptionType") or "")
    return (True, "%s (%s)" % (who, plan) if plan else who)


def connect_detail(line):
    """The CLI's own status line, minus the "logged in" it opens with:
    the pill already says "Signed in", so repeating it there reads as
    "Signed in — Logged in to github.com …"."""
    text = line.strip()
    for prefix in ("logged in to ", "logged in as ", "logged in "):
        if text.lower().startswith(prefix):
            return text[len(prefix):].strip()
    return text


def parse_codex_status(proc):
    """`codex login status` prints e.g. "Logged in using ChatGPT".

    Deliberately reported as "signed in locally": it is a LOCAL check, so
    it keeps saying that for credentials the backend has already
    invalidated (README, Codex sign-in). Pairing is what discovers those.
    """
    lines = [x.strip() for x in ((proc.stdout or "") + (proc.stderr or "")).splitlines()]
    first = next((x for x in lines if x), "")
    low = first.lower()
    if proc.returncode == 0 and "logged in" in low and "not logged in" not in low:
        return (True, connect_detail(first))
    return (False, "")


_GH_ACCOUNT_RE = re.compile(r"^\S+ account (\S+)(?: \((.+)\))?$")


def parse_gh_status(proc):
    """`gh auth status` prints "Logged in to github.com account <login>
    (<source>)". <source> is GH_TOKEN when the env store's key is what
    gh is using -- which is exactly what the card must say -- but it is
    just as often the on-disk credential store gh wrote the token to
    (a hosts.yml path, or "keyring"), which is internal detail nobody
    asked for (issue #666). So only a token-env source is kept; anything
    else is dropped and the login stands on its own."""
    text = (proc.stdout or "") + (proc.stderr or "")
    for raw in text.splitlines():
        line = raw.strip().lstrip("✓").strip()
        if line.lower().startswith("logged in to"):
            detail = connect_detail(line)
            m = _GH_ACCOUNT_RE.match(detail)
            if not m:
                return (True, detail)
            login, source = m.group(1), m.group(2)
            if source and source.upper() in ("GH_TOKEN", "GITHUB_TOKEN"):
                return (True, "%s (%s)" % (login, source))
            return (True, login)
    return (False, "")


def parse_defang_status(proc):
    """`defang whoami --json` prints the account as JSON on stdout and
    exits 0 when signed in; signed out is a non-zero exit with nothing on
    stdout ("Error: missing bearer token" goes to stderr instead), so the
    exit code is checked before anything is parsed as JSON.

    email/name come from a userinfo fetch the CLI only makes when it thinks
    it has a TTY (auth.go's `global.HasTty` gate), which a piped probe never
    has — so both are commonly absent even while signed in, and the pill
    falls back to the fields that are always there.
    """
    if proc.returncode != 0:
        return (False, "")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return (False, "")
    if not isinstance(data, dict):
        return (False, "")
    who = str(data.get("email") or data.get("name")
              or data.get("workspace") or "signed in")
    tier = str(data.get("subscriberTier") or "")
    return (True, "%s (%s)" % (who, tier) if tier else who)


def parse_agy_status(proc):
    """`agy models` is the nearest thing Antigravity has to a status
    command: it has no `auth status`, `login` or `logout` subcommand. Signed
    out, it prints "Please sign in to view available models" and exits 1;
    signed in, it lists the models and exits 0. Neither answer names the
    account, so the pill says only "Signed in".
    """
    if proc.returncode != 0:
        return (False, "")
    text = ((proc.stdout or "") + (proc.stderr or "")).lower()
    if "please sign in" in text:
        return (False, "")
    return (True, "")


def parse_whatsapp_status(proc):
    if proc.returncode != 0:
        return (False, "")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return (False, "")
    if not isinstance(data, dict):
        return (False, "")
    if data.get("connected") is True:
        return (True, "linked device connected")
    if data.get("paired") is True:
        return (False, "device linked; bridge is connecting")
    return (False, "")


CONNECT_PARSERS = {
    "claude": parse_claude_status,
    "codex": parse_codex_status,
    "gh": parse_gh_status,
    "defang": parse_defang_status,
    "agy": parse_agy_status,
    "whatsapp": parse_whatsapp_status,
}

# One row per flow, in render order. `start` and `status` are argv tails
# appended to the flow's binary; nothing is passed through a shell except
# the pane wrapper built in connect_start (via shlex.quote).
CONNECT_DEFS = [
    {
        "id": "claude",
        "binary": "claude",
        "attr": "claude-code",
        "label": "Claude Code",
        "note": "Sign in with your Claude subscription or Anthropic "
                "Console account.",
        "start": ["auth", "login"],
        "status": ["auth", "status"],
        "logout": ["auth", "logout"],
        "remove": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
        "parse": "claude",
        "hosts": ("claude.com", "claude.ai", "anthropic.com"),
        "needs_code": True,
        "show_code": False,
        "unset": (),
        "shadow": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
        "prompt_re": None,
        "destructive": False,
    },
    {
        "id": "codex",
        "binary": "codex",
        "attr": "codex",
        "label": "Codex",
        "note": "Sign in with your OpenAI account. Follow the link and "
                "enter the code shown here.",
        "start": ["login", "--device-auth"],
        "status": ["login", "status"],
        "logout": ["logout"],
        "remove": ("OPENAI_API_KEY",),
        "parse": "codex",
        "hosts": ("openai.com", "chatgpt.com"),
        "needs_code": False,
        "show_code": True,
        "unset": (),
        "shadow": ("OPENAI_API_KEY",),
        "prompt_re": None,
        # --device-auth DELETES stored credentials as it starts and does
        # not restore them if the flow is abandoned (README), so signing
        # in again is a destructive act and asks first.
        "destructive": True,
    },
    {
        "id": "github",
        "binary": "gh",
        "attr": "gh",
        "label": "GitHub",
        "note": "Uses GitHub's secure sign-in process. You will not need "
                "to create an app or paste a token.",
        "start": ["auth", "login", "--hostname", "github.com",
                  "--git-protocol", "https", "--web",
                  "--scopes", "repo,read:org,workflow"],
        "status": ["auth", "status", "--hostname", "github.com"],
        "logout": ["auth", "logout", "--hostname", "github.com"],
        "remove": ("GH_TOKEN", "GITHUB_TOKEN"),
        "parse": "gh",
        "hosts": ("github.com",),
        "needs_code": False,
        "show_code": True,
        # gh REFUSES to store a credential while GH_TOKEN is set in its
        # environment, so the SIGN-IN pane clears it (a login-time rule
        # only — the status probe above deliberately keeps it, because
        # that is what the sessions actually use).
        "unset": ("GH_TOKEN", "GITHUB_TOKEN"),
        "shadow": ("GH_TOKEN", "GITHUB_TOKEN"),
        # gh asks TWO keypress questions, and both have to be answered or
        # the flow wedges. "Authenticate Git with your GitHub
        # credentials?" comes FIRST, before gh contacts GitHub at all, and
        # (contrary to connect_server_path's earlier hope) it is asked
        # whether or not git is on PATH — so matching only "Press Enter"
        # left gh blocked on it, no device code was ever printed, and the
        # card hung at "Starting the sign-in…" (agent-box#400). Enter
        # accepts the default (Yes), which is what signing in via gh
        # wants. "Press Enter to open github.com…" is the second.
        "prompt_re": re.compile(
            r"Authenticate Git with your GitHub credentials|Press Enter",
            re.IGNORECASE),
        "destructive": False,
    },
    {
        "id": "defang",
        "binary": "defang",
        # No nixpkgs attribute: defang is not in nixpkgs. It is fetched from
        # a pinned expression instead, named by AGENT_BOX_CONNECT_EXPRS, so
        # this card is installable on both backends (issue #461).
        "attr": None,
        "label": "Defang Deploy",
        "note": "Opens Defang's secure sign-in page in your browser.",
        "start": ["login", "--non-interactive=false"],
        "status": ["whoami", "--json"],
        "logout": ["logout", "--non-interactive"],
        "remove": ("DEFANG_ACCESS_TOKEN",),
        "parse": "defang",
        "hosts": ("defang.io",),
        # The CLI polls the auth server on its own (auth.go's
        # StartAuthCodeFlow) until the browser tab approves it — unlike
        # claude, nothing is ever shown for the user to type back here.
        "needs_code": False,
        "show_code": False,
        "unset": ("DEFANG_ACCESS_TOKEN", "DEFANG_WORKSPACE"),
        "shadow": ("DEFANG_ACCESS_TOKEN",),
        # Unlike `shadow`, DEFANG_WORKSPACE is not a credential override.
        # It still belongs in probes because it is what sessions use.
        "session_env": ("DEFANG_ACCESS_TOKEN", "DEFANG_WORKSPACE"),
        "prompt_re": None,
        "destructive": False,
    },
    {
        # The flow id is the harness name, as for claude and codex, so the
        # eager-install table (AGENT_BOX_CONNECT_BINS) and the session that
        # starts once sign-in lands (connect_signed_in) line up with it.
        "id": "agy",
        "binary": "agy",
        "attr": "antigravity-cli",
        "label": "Antigravity (agy)",
        "note": "Google's Antigravity CLI, which runs Gemini models. Sign "
                "in with your Google account: follow the link, then paste "
                "the code Google shows you here.",
        # agy has no sign-in subcommand: signing in is the first screen of
        # its TUI, so the pane runs the bare CLI and answers that screen.
        "start": [],
        # Every agy run writes a fresh log file under
        # ~/.gemini/antigravity-cli/log, and the page probes every
        # CONNECT_STATUS_TTL seconds while it is open. --log-file is a
        # global flag, so it has to come before the subcommand.
        "status": ["--log-file", "/dev/null", "models"],
        # agy breaks a long line ITSELF at the pane width, with a leading
        # space on the next line, so capture-pane -J cannot join it. Its
        # Google sign-in URL is 704 characters (agy 1.5.21); at the default
        # 512 columns the card took the first 510, without `scope`, and
        # Google answered "Error 400: invalid_scope".
        "cols": 4096,
        # No native sign-out outside the TUI (`/logout` in a session), so
        # the card offers none rather than a button that cannot work.
        "logout": None,
        "remove": (),
        "parse": "agy",
        # The sign-in link is accounts.google.com. Its redirect is
        # antigravity.google's own page, which shows the code to paste
        # back, so the flow works from a box nobody's browser runs on.
        "hosts": ("accounts.google.com",),
        "needs_code": True,
        "show_code": False,
        "unset": (),
        "shadow": (),
        # "1. Google OAuth" is preselected; Enter takes it. The match spans
        # the menu's last lines, not just the key-hint footer it ends with,
        # because that footer is the same under every menu agy draws.
        "prompt_re": re.compile(
            r"Select login method:\s*\n\s*> 1\. Google OAuth"),
        "prompt_lines": 4,
        # A rejected code is not an exit either: agy reports "Got an error:
        # token exchange failed ..." and waits on "Press any key to go back".
        # Matching it fails the card at once, instead of after CONNECT_TTL,
        # and lets "Sign in" start over.
        "error_re": re.compile(r"Got an error: .*\n.*Press any key to go back"),
        # The TUI does not exit once signed in; it opens a session. So
        # success is a status probe that started after the pane did, and
        # the card closes the pane itself (see connect_state).
        "exits": False,
        "destructive": False,
    },
    {
        "id": "whatsapp",
        "binary": "agent-box-whatsapp",
        "attr": None,
        "label": "WhatsApp",
        "note": "Link your personal WhatsApp account by phone-number code. "
                "The WhatsApp chat is end-to-end encrypted; message text is "
                "also stored on this box for delivery.",
        "start": ["pair"],
        "status": ["status"],
        "logout": ["unlink"],
        "remove": ("LOCAL_WHATSAPP_PHONE",),
        "parse": "whatsapp",
        "hosts": (),
        "needs_code": False,
        "show_code": True,
        "unset": (),
        "shadow": (),
        "prompt_re": None,
        "destructive": False,
    },
]

_connect_status_cache = {}
# The Defang CLI's structured workspace list, populated beside its status
# probe. It contains names and ids only; no token or env value is cached.
_defang_workspaces_cache = []
# flow id -> wall-clock time the cached answer's probe STARTED, so an answer
# can be compared with the sign-in completion marker's mtime (issue #751).
_connect_probe_began = {}
_connect_invalidated_at = {}
_connect_probing = set()
# flow id -> wall-clock time connect_start spawned its sign-in pane. The
# boundary a non-exiting flow's success probe must start after; tmux's own
# #{session_created} is whole seconds, too coarse to order against a probe.
_connect_started = {}
_connect_lock = threading.Lock()
_connect_mutation_lock = threading.Lock()


def connect_flows():
    """Every card this box can show, installed or not (issue #416).

    A card used to exist only where its binary did, which made the lazy
    box a chicken-and-egg: with the CLIs out of the closure there was no
    GitHub card to press, and pressing it is how you would get gh. So the
    card list is CONNECT_DEFS, and the binary is per-card STATE.

    Resolution order mirrors the supervisor's agent_bin: the eval-time
    table first (an eagerly installed CLI keeps its pinned store path),
    then this user's own profile, which is where a lazy install lands and
    is already first on a session's PATH. flow["bin"] is None when
    neither has it — the card then offers to install it.

    Mirroring agent_bin includes its existence check, which matters more
    now than it reads. A table entry can name a binary that is not there:
    the native backend builds the table from a fixed layout
    ("<profile>/bin/claude") whether or not the profile was built with that
    harness, and the module names defang at the path its BACKGROUND unit
    will eventually install it to (issue #373). Taking such an entry at its
    word reported "Signed in?"-able state for a CLI that cannot be
    executed, and shadowed the profile copy a lazy install had just put
    down.
    """
    flows = []
    for spec in CONNECT_DEFS:
        flow = dict(spec)
        # Where this card would fetch the CLI from, if it is missing: a
        # nixpkgs attribute, or a pinned expression file for a CLI nixpkgs
        # does not carry (issue #461). Either one makes the card live.
        flow["expr"] = CONNECT_EXPRS.get(spec["id"])
        fetchable = bool(spec["attr"] or flow["expr"])
        binary = CONNECT_BINS.get(spec["id"])
        if binary and not os.access(binary, os.X_OK):
            binary = None
        if not binary and fetchable:
            candidate = os.path.join(
                os.path.expanduser("~"), ".nix-profile", "bin", spec["binary"])
            if os.access(candidate, os.X_OK):
                binary = candidate
        flow["bin"] = binary
        # Never a DEAD card: one whose CLI is absent and which cannot be
        # installed from here has no button and nothing to say, which is
        # worse than not being there (the reasoning agentbox already
        # applied when it left defang out of a native box's cards). A card
        # therefore appears when the CLI is here, OR when pressing it
        # would get it — from nixpkgs, or from a pinned expression.
        if binary or fetchable:
            flows.append(flow)
    return flows


def connect_flow(flow_id):
    for flow in connect_flows():
        if flow["id"] == flow_id:
            return flow
    return None


def connect_pane(flow_id):
    return CONNECT_PREFIX + flow_id


def connect_target(flow_id):
    """The flow's pane, as a tmux TARGET-PANE.

    The trailing colon is load-bearing: `=name` is an exact SESSION
    target, and capture-pane/send-keys resolve a pane, so they answer
    "can't find pane" for it. `=name:` is that session's active pane,
    which is the only pane these sessions ever have.
    """
    return "=" + connect_pane(flow_id) + ":"


def connect_status_env(flow):
    """The environment a SESSION would give this CLI.

    The card answers "are my sessions signed in?", and for these CLIs an
    environment variable answers that before any stored credential does.
    This daemon's unit does not load the env store (the supervisor's spawn
    wrapper does, per session), so a probe run with our own environment
    would report "not signed in" on a box whose sessions are perfectly
    authenticated through a hand-set GH_TOKEN. Lift exactly the keys this
    flow cares about out of the store, so the pill matches what the
    terminal would say. No value is ever rendered.
    """
    env = dict(os.environ)
    stored = as_dict(load(ENV_FILE))
    for key in flow.get("session_env", flow["shadow"]):
        if key in stored:
            env[key] = stored[key]
    return env


def connect_run(flow, args, timeout=15, unset=()):
    """Run one of the flow's own subcommands. None on any failure —
    a missing binary or a hung status call must not 500 the page."""
    # Not installed yet (issue #416): there is nothing to ask, and asking
    # would be a TypeError on None rather than the "no" the card wants.
    if not flow["bin"]:
        return None
    try:
        env = connect_status_env(flow)
        for key in unset:
            env.pop(key, None)
        return subprocess.run(
            [flow["bin"]] + list(args),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def whatsapp_profile(value=None):
    """Read or set the optional profile used by an untargeted bridge.

    The bridge owns this private, per-user setting so a WhatsApp command and
    this card update the same state. The page only ever sends a profile NAME;
    the helper validates and writes it without exposing any other bridge data.
    """
    flow = connect_flow("whatsapp")
    if flow is None:
        return None
    args = ["profile"] + ([value or "default"] if value is not None else [])
    proc = connect_run(flow, args)
    if proc is None or proc.returncode != 0:
        return None
    try:
        profile = json.loads(proc.stdout or "{}").get("profile")
    except (ValueError, AttributeError):
        return None
    return profile if isinstance(profile, str) and PROFILE_NAME_RE.fullmatch(profile) else ""


def render_whatsapp_profile_field():
    current = whatsapp_profile()
    # "default" is the CLI's word for "no selection", so a profile with that
    # name cannot be chosen here.
    profiles = {n: v for n, v in read_profiles().items() if n != "default"}
    choices = [""] + sorted(profiles)
    if current and current not in profiles:
        choices.append(current)
    options = "".join(
        '<option value="%s"%s>%s</option>' % (
            html.escape(name), " selected" if name == current else "",
            html.escape(name + (" (missing)" if name and name not in profiles else ""))
            if name else "Use box default profile")
        for name in choices)
    return ('<label class="field conn-field"><span class="note">Profile for a '
            'new WhatsApp session</span><select name="profile">%s</select></label>'
            % options)


def render_defang_workspace_field(state):
    """The Defang workspace picker, only when there is a real choice."""
    workspaces = state.get("workspaces") or []
    if state["state"] != "connected" or len(workspaces) <= 1:
        return ""
    options = "".join(
        '<option value="%s"%s>%s</option>' % (
            html.escape(row["id"], quote=True),
            " selected" if row.get("current") else "",
            html.escape(row["name"]),
        )
        for row in workspaces
    )
    return (
        '<div class="conn-step"><form method="post" action="%s/connect/configure" '
        'class="row conn-form"><input type="hidden" name="flow" value="defang">'
        '<label class="field conn-field"><span class="note">Workspace for deployments'
        '</span><select name="workspace" required>%s</select></label>'
        '<button type="submit" class="btn">Save workspace</button></form></div>'
        % (html.escape(BASE), options)
    )


def parse_defang_workspaces(proc):
    """The stable rows from `defang workspace ls --json`, or None.

    IDs are what a later selection writes. Refuse a malformed row instead of
    giving an arbitrary CLI string a path into the env store; keep the valid
    rows when one sibling is bad so one provider-managed workspace cannot
    hide the rest.
    """
    if proc is None or proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    rows = []
    seen = set()
    for raw in data[:100]:
        if not isinstance(raw, dict):
            continue
        workspace_id = raw.get("id")
        name = raw.get("name")
        if (not isinstance(workspace_id, str)
                or not isinstance(name, str)
                or not workspace_id or not name
                or len(workspace_id) > 200 or len(name) > 200
                or workspace_id in seen):
            continue
        seen.add(workspace_id)
        rows.append({
            "id": workspace_id,
            "name": name,
            "current": raw.get("current") is True,
        })
    return rows


def connect_probe(flow):
    """Ask one CLI whether it is signed in, off the request path."""
    global _defang_workspaces_cache
    try:
        began = time.time()
        proc = connect_run(flow, flow["status"])
        value = (False, "") if proc is None else CONNECT_PARSERS[flow["parse"]](proc)
        workspaces = None
        if flow["id"] == "defang":
            workspaces = parse_defang_workspaces(
                connect_run(flow, ["workspace", "ls", "--json"])
            )
            # `workspace ls` deliberately remains usable when a saved
            # DEFANG_WORKSPACE is stale. Treat a successful authenticated
            # list as signed in even when `whoami` rejected that selection,
            # so the picker can offer a workspace that still exists.
            if workspaces is not None and not value[0]:
                current = next(
                    (row["name"] for row in workspaces if row["current"]),
                    "signed in",
                )
                value = (True, current)
        with _connect_lock:
            # A logout that finished after this probe began invalidated its
            # answer. Do not let an in-flight pre-logout status overwrite the
            # empty cache with the credential it saw before removal.
            if began >= _connect_invalidated_at.get(flow["id"], 0.0):
                _connect_status_cache[flow["id"]] = (time.monotonic(), value)
                _connect_probe_began[flow["id"]] = began
                if flow["id"] == "defang":
                    # A failed list must not leave another account's choices on
                    # screen after a re-login. The next status refresh retries.
                    _defang_workspaces_cache = workspaces or []
    finally:
        with _connect_lock:
            _connect_probing.discard(flow["id"])


def connect_expire(flow_id):
    """Mark this flow's cached status stale, keeping the value.

    Used the moment the CLI exits: the cached answer predates the sign-in
    it just finished, so the next read must re-probe. The value is kept so
    the card still has something to render, and the stamp — not the entry —
    is what is dropped, so a probe landing concurrently is never lost.
    """
    with _connect_lock:
        hit = _connect_status_cache.get(flow_id)
        if hit:
            _connect_status_cache[flow_id] = (0.0, hit[1])


def connect_forget(flow_id):
    """Drop a connection answer and reject probes that predate this call."""
    with _connect_lock:
        _connect_invalidated_at[flow_id] = time.time()
        _connect_status_cache.pop(flow_id, None)
        _connect_probe_began.pop(flow_id, None)


def connect_logout_commands(flow):
    """Native logout argv lists, or None when they cannot be determined.

    GitHub may keep several accounts for one host, and `gh auth logout`
    prompts when no user is named. Its structured status output lists every
    local account without exposing a token, so remove each explicitly. Other
    providers have one user-level credential store and one logout command.
    """
    if flow["logout"] is None:
        return None
    if flow["id"] != "github":
        return [flow["logout"]]
    proc = connect_run(
        flow, ["auth", "status", "--hostname", "github.com", "--json", "hosts"],
        unset=flow["remove"])
    if proc is None or proc.returncode != 0:
        return None
    try:
        accounts = json.loads(proc.stdout or "{}").get("hosts", {}).get("github.com", [])
    except (ValueError, AttributeError):
        return None
    if not isinstance(accounts, list):
        return None
    logins = []
    for account in accounts:
        login = account.get("login") if isinstance(account, dict) else None
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
            return None
        if login not in logins:
            logins.append(login)
    return [flow["logout"] + ["--user", login] for login in logins]


def connect_confirmed_disconnected(flow, proc):
    """True only when a status answer explicitly says there is no login.

    The normal card parsers intentionally collapse every error into "not
    connected". That is the safe rendering default, but it is not enough to
    justify deleting an agent-box API key after a failed logout: a network
    error, malformed output, or a broken CLI must remain unknown here.
    """
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().lower()
    if flow["id"] == "claude":
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError:
            return False
        return isinstance(data, dict) and data.get("loggedIn") is False
    if flow["id"] == "codex":
        return "not logged in" in text
    if flow["id"] == "github":
        return "not logged into any github hosts" in text
    if flow["id"] == "defang":
        return "missing bearer token" in text
    if flow["id"] == "agy":
        return "please sign in" in text
    if flow["id"] == "whatsapp":
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError:
            return False
        return (proc.returncode == 0 and isinstance(data, dict)
                and data.get("paired") is False)
    return False


def connect_logout(flow):
    """Run the provider's logout and remove agent-box overrides.

    Returns None on success or a short user-facing error. The operation is
    idempotent: a native logout that says there was no stored credential is a
    success when the provider's own status command agrees. Environment
    overrides are removed only after that point, so a failed native logout
    does not silently turn a partial mutation into a reported success.
    """
    if flow["logout"] is None:
        return ("%s has no sign-out command outside its own terminal. Run "
                "/logout in a session that runs it." % flow["label"])
    with _connect_mutation_lock:
        commands = connect_logout_commands(flow)
        if commands is None:
            return "Could not inspect the stored %s sign-in." % flow["label"]
        for args in commands:
            proc = connect_run(flow, args, unset=flow["remove"])
            if proc is None:
                return "Could not run the %s sign-out command." % flow["label"]
            if proc.returncode != 0:
                status = connect_run(flow, flow["status"], unset=flow["remove"])
                if status is None:
                    return ("Could not verify whether %s signed out. Try again."
                            % flow["label"])
                if not connect_confirmed_disconnected(flow, status):
                    return ("%s may still be connected; its sign-out command failed."
                            % flow["label"])
        try:
            delete_keys(flow["remove"])
        except OSError:
            return ("%s signed out, but its saved agent-box secret could not be "
                    "removed." % flow["label"])
        connect_forget(flow["id"])
        return None


def connect_fresh(flow_id):
    """True when this flow's cached status is younger than the TTL."""
    with _connect_lock:
        hit = _connect_status_cache.get(flow_id)
    return bool(hit) and time.monotonic() - hit[0] < CONNECT_STATUS_TTL


def connect_status(flow):
    """Cached (connected, detail), or None while nothing is known yet.

    This NEVER blocks the request. A render asks every card, each answer
    forks a real CLI, and `gh auth status` talks to GitHub — so a slow or
    unreachable network held the whole settings page, past the 10s client
    timeout, for a page that has nothing to do with these cards (caught by
    settings-page.nix, not by connect.nix, which stubs the CLIs). A stale
    answer plus a background refresh is the right trade for a status pill:
    the page polls, and the truth lands a beat later.
    """
    now = time.monotonic()
    with _connect_lock:
        hit = _connect_status_cache.get(flow["id"])
        stale = not hit or now - hit[0] >= CONNECT_STATUS_TTL
        if stale and flow["id"] not in _connect_probing:
            _connect_probing.add(flow["id"])
            threading.Thread(
                target=connect_probe, args=(flow,), daemon=True
            ).start()
    return hit[1] if hit else None


DEFANG_ACCESS_TOKEN_KEY = "DEFANG_ACCESS_TOKEN"
DEFANG_WORKSPACE_KEY = "DEFANG_WORKSPACE"


def defang_stored_env():
    """The two Defang settings whose interaction changes the picker."""
    try:
        stored = as_dict(load(ENV_FILE))
    except (OSError, ValueError):
        return {}
    return {
        key: stored.get(key, "")
        for key in (DEFANG_ACCESS_TOKEN_KEY, DEFANG_WORKSPACE_KEY)
    }


def session_is_daemon(entry):
    """Recognize the canonical daemon bit and both pre-#915 encodings."""
    if not isinstance(entry, dict):
        return False
    agent = entry.get("agent")
    return (entry.get("remoteControlDaemon") is True
            or (agent == "claude"
                and entry.get("remoteControlServer") is True)
            or (agent == "codex" and entry.get("remoteControl") is True))


def defang_workspaces():
    """Workspace rows with the Station's explicit selection marked current.

    The env store remains write-only for secrets. This reads one documented,
    non-secret setting and only reflects it when it exactly matches a
    workspace the CLI just returned; an arbitrary stored value is never sent
    to a caller.
    """
    with _connect_lock:
        rows = [dict(row) for row in _defang_workspaces_cache]
    stored = defang_stored_env()
    selected = stored.get(DEFANG_WORKSPACE_KEY, "")
    # An access token is minted for one fixed workspace. The CLI identifies
    # that row as current; other rows are informational and cannot be chosen
    # without making ordinary commands reject the token/workspace mismatch.
    if stored.get(DEFANG_ACCESS_TOKEN_KEY):
        rows = [row for row in rows if row["current"]]
        selected = ""
    match = next(
        (row for row in rows
         if selected and selected in (row["id"], row["name"])),
        None,
    )
    if match:
        for row in rows:
            row["current"] = row is match
    return rows, bool(match)


def set_defang_workspace(flow, workspace_id):
    """Validate then persist an id; return (status, message) on refusal."""
    global _defang_workspaces_cache
    rows = parse_defang_workspaces(
        connect_run(flow, ["workspace", "ls", "--json"])
    )
    if rows is None:
        return (503, "Could not list Defang workspaces. Try again.")
    chosen = next((row for row in rows if row["id"] == workspace_id), None)
    if chosen is None:
        return (400, "Choose a workspace from the list.")
    if (defang_stored_env().get(DEFANG_ACCESS_TOKEN_KEY)
            and not chosen["current"]):
        return (
            400,
            "The configured DEFANG_ACCESS_TOKEN is limited to its current workspace.",
        )
    set_key(DEFANG_WORKSPACE_KEY, chosen["id"])
    with _connect_lock:
        _defang_workspaces_cache = rows
    connect_expire("defang")
    return None


def tmux_sessions():
    """(server_up, {session names}) from ONE `tmux list-sessions`.

    Both facts are needed for every card, and each call is a process:
    "is the server up" is not the same question as "is this pane live",
    but it is the same fork.
    """
    proc = tmux("list-sessions", "-F", "#S")
    if proc is None or proc.returncode != 0:
        return (False, set())
    return (True, {line for line in proc.stdout.splitlines() if line})


def tmux_server_up():
    """True when the user's tmux server is already running.

    connect_start REFUSES to start one. `tmux new-session` starts a
    server when none is running, and that server outlives the request —
    so a pane created with no server would make THIS daemon the parent of
    every session the supervisor later spawns, moving the agents out of
    the hardened agent unit's namespace and cgroup and into the settings
    daemon's (which, unlike theirs, keeps NoNewPrivileges off for its
    sudo'd password helper). The sign-in pane must be a child of the
    agent unit's server or it must not exist.
    """
    return tmux_sessions()[0]


def connect_capture(flow_id):
    """The pane's text, wrapped lines rejoined, scrollback included."""
    proc = tmux("capture-pane", "-p", "-J", "-S", "-200",
                "-t", connect_target(flow_id))
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout


def connect_age(flow_id):
    proc = tmux("display-message", "-p", "-t", connect_target(flow_id),
                "#{session_created}")
    if proc is None or proc.returncode != 0:
        return None
    try:
        return max(0.0, time.time() - int(proc.stdout.strip()))
    except ValueError:
        return None


def connect_stuck(flow, text):
    """True when a CLI that does not exit on failure is showing its error
    screen (the flow's `error_re`, matched against the last lines)."""
    pattern = flow.get("error_re")
    if pattern is None:
        return False
    lines = [x for x in (text or "").splitlines() if x.strip()]
    return bool(pattern.search("\n".join(lines[-6:])))


def connect_signed_in_since_start(flow_id):
    """True when ONE snapshot of the cached status is fresh, says signed
    in, and comes from a probe that began after the sign-in pane started.

    The value, its stamp and its probe start are read under one lock, so a
    refresh landing mid-check cannot pair an old "signed in" with a new
    probe's timing. The boundary is the time connect_start recorded; a pane
    this daemon did not start (it restarted mid-flow) falls back to tmux's
    whole-second creation time, rounded UP so an earlier probe never
    qualifies.
    """
    with _connect_lock:
        started = _connect_started.get(flow_id)
        hit = _connect_status_cache.get(flow_id)
        began = _connect_probe_began.get(flow_id, 0.0)
    if started is None:
        age = connect_age(flow_id)
        if age is None:
            return False
        started = int(time.time() - age) + 1
    if not hit or time.monotonic() - hit[0] >= CONNECT_STATUS_TTL:
        return False
    return bool(hit[1][0]) and began >= started


def connect_trusted_url(text, hosts):
    """The first https URL on a host this flow is allowed to send the
    user to. Host-anchored on purpose: the page turns this into a link
    the user is asked to trust, so a future CLI change (or anything else
    that reaches the pane) must not be able to pick the destination."""
    for match in CONNECT_URL_RE.finditer(text or ""):
        candidate = match.group(0)
        while candidate and candidate[-1] in ").,;:'\"":
            candidate = candidate[:-1]
        try:
            parsed = urllib.parse.urlsplit(candidate)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https":
            continue
        if any(host == h or host.endswith("." + h) for h in hosts):
            return candidate
    return None


# The WhatsApp bridge prints each pairing QR payload on a line of its own and
# a later line replaces an earlier one (about every 20 s). The payload is
# base64 groups joined by commas behind a version prefix.
WHATSAPP_QR_RE = re.compile(r"^WhatsApp pairing QR: ([A-Za-z0-9+/=,@._-]{16,1024})\s*$",
                            re.MULTILINE)


def connect_pairing_qr(text):
    """The newest WhatsApp pairing QR payload in the pane, or None."""
    found = WHATSAPP_QR_RE.findall(text or "")
    return found[-1] if found else None


def connect_user_code(text, flow_id=None):
    """The one-time code a device flow prints in the pane. Searched with
    URLs removed, so a `code=` query parameter cannot pose as one."""
    if flow_id == "whatsapp":
        match = re.search(r"WhatsApp pairing code: ([A-Z0-9]{8})\b", text or "")
        return match.group(1) if match else None
    stripped = CONNECT_URL_RE.sub(" ", text or "")
    for match in CONNECT_CODE_RE.finditer(stripped):
        code = match.group(1).upper()
        if code not in CONNECT_PROSE:
            return code
    return None


def connect_error(text):
    """A short, redacted tail of the pane for a flow that ended without
    signing in — the CLI's own words are the only diagnostic there is."""
    lines = []
    for raw in (text or "").splitlines():
        line = CONNECT_EXIT_RE.sub("", raw).strip()
        line = "".join(ch for ch in line if ch == " " or ch.isprintable())
        if line:
            lines.append(line)
    lines = [x for x in lines
             if not CONNECT_NOISE_RE.search(x) and not CONNECT_URL_RE.search(x)]
    blamed = [x for x in lines if CONNECT_BLAME_RE.search(x)]
    picked = (blamed or lines)[-2:]
    if not picked:
        return ""
    tail = CONNECT_SECRET_RE.sub("[redacted]", " ".join(picked))
    return tail[:CONNECT_ERROR_MAX]


# The config directory each harness keeps its stored login in, and the
# variable that moves it. A session whose environment points that variable
# somewhere else reads a DIFFERENT credential store from the one the card
# just signed in, so a restart would not change what it runs with.
RELOGIN_CONFIG_DIRS = {
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
    "codex": ("CODEX_HOME", "~/.codex"),
}
# How long the page can surface which sessions a sign-in restarted.
RELOGIN_NOTICE_TTL = 600
# Where a harness's sign-in pane records that its CLI exited 0 (issue #751).
# Written by the PANE, not by a render: the pane closes itself
# CONNECT_LINGER seconds after the CLI exits, and a device flow finishes in
# a browser on another device, so no render need land inside that window.
# The marker is what lets the next one, however late, finish the sign-in.
CONNECT_DONE_DIR = os.path.join(HOME_DIR, ".local", "state", "agent-box")
# flow id -> (monotonic stamp, text) for page-level feedback.
_relogin_notices = {}


def connect_done_path(flow_id):
    return os.path.join(CONNECT_DONE_DIR, "connect-%s.done" % flow_id)


def connect_claim_done(flow_id):
    """The time this flow's last successful sign-in finished, or None.

    Claiming removes the marker, and only one unlink of it can succeed, so
    of the several renders that can see one sign-in finish, exactly one
    acts on it.
    """
    path = connect_done_path(flow_id)
    try:
        when = os.stat(path).st_mtime
        os.unlink(path)
    except OSError:
        return None
    return when


def supervisor_environ():
    """The session supervisor's own environment, or {} when it cannot be
    read.

    Sessions inherit it through the tmux server the supervisor starts, and
    so does the sign-in pane, so it carries whatever the box configuration
    gives a session before env-exec's overlays: the per-user `environment`
    option and `environmentFiles` secrets alike. This daemon's own
    environment has neither.
    """
    for pid in find_supervisor_pids():
        try:
            with open("/proc/%d/environ" % pid, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        env = {}
        for item in raw.split(b"\0"):
            key, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and key:
                env[key] = value
        return env
    return {}


def relogin_reason(flow, entry, stored, base):
    """Why a restart would NOT hand this session the login the card just
    stored, or "" when it would.

    Answered from what the session gets on its NEXT spawn: the supervisor's
    environment (`base`), then env-exec's overlays (the env store, then the
    session's profile), since that is exactly what a restart would change.
    A key that shadows the login wins over it in the harness itself, so that
    session was never using the login. A config dir other than the one the
    sign-in pane wrote to (which sees `base` only) means the session reads
    another credential store entirely.
    """
    env = dict(base)
    env.update(stored)
    profile = entry.get("profile")
    if isinstance(profile, str) and PROFILE_NAME_RE.fullmatch(profile):
        for key, value in as_dict(load(profile_path(profile))).items():
            if key not in PROFILE_RESERVED:
                env[key] = value
    for key in flow["shadow"]:
        if env.get(key):
            return "uses " + key
    var, default = RELOGIN_CONFIG_DIRS.get(flow["id"], (None, None))
    if var:
        def where(e):
            return os.path.realpath(os.path.expanduser(e.get(var) or default))
        if where(env) != where(base):
            return "has its own " + var
    return ""


def restart_login_sessions(flow, signed_in_at):
    """Restart the running sessions that were started with the login this
    sign-in just replaced.

    Every claude (or codex) session on the box shares one stored login and
    reads it once, at start: when the login expires, they all break together
    (remote-control sessions drop, each pane asks for /login), and signing
    in again from the card fixed none of them until each was restarted by
    hand. codex is the sharper case: `login --device-auth` DELETES the old
    credential when it starts, so every running codex session is holding
    one that no longer exists.

    Restart is the Restart button's kill: the supervisor respawns the
    session and resumes its transcript. Only sessions created before
    `signed_in_at` qualify, since a later one already started with the new
    login. Left alone: stopped sessions (they read the new login when
    started), died ones (the post-mortem pane is kept for reading), and any
    whose environment means a restart would not change its credential
    (relogin_reason). Returns the page feedback, or None when there was
    nothing to say.
    """
    flow_id = flow["id"]
    proc = tmux("list-sessions", "-F", "#S #{session_created}")
    if proc is None or proc.returncode != 0:
        return None
    started = {}
    for line in proc.stdout.splitlines():
        name, _, created = line.partition(" ")
        if created.isdigit():
            started[name] = int(created)
    stored = as_dict(load(ENV_FILE))
    base = supervisor_environ()
    restarted, kept = [], []
    for name, entry in sorted(read_sessions().items()):
        if (not SESSION_RE.match(name) or entry.get("agent") != flow_id
                or entry.get("stopped") or crashed_status(entry) is not None
                or started.get(name, signed_in_at + 1) > signed_in_at):
            continue
        reason = relogin_reason(flow, entry, stored, base)
        if reason:
            kept.append("%s (%s)" % (name, reason))
            continue
        kill_session(name)
        restarted.append(name)
    parts = []
    if restarted:
        parts.append("Restarted %s so %s the new sign-in: %s." % (
            "1 session" if len(restarted) == 1 else "%d sessions" % len(restarted),
            "it uses" if len(restarted) == 1 else "they use",
            ", ".join(restarted)))
    if kept:
        parts.append("Left running: %s." % ", ".join(kept))
    if not parts:
        _relogin_notices.pop(flow_id, None)
        return None
    _relogin_notices[flow_id] = (time.monotonic(), " ".join(parts))
    return _relogin_notices[flow_id][1]


def connect_signed_in(flow):
    """Everything a completed harness sign-in sets in motion: restart the
    sessions on the old login, once per sign-in (issue #751), then make sure
    one session exists at all (issue #504). Returns the card's error, if
    starting that session failed."""
    flow_id = flow["id"]
    signed_in_at = connect_claim_done(flow_id)
    if signed_in_at is not None and flow_id in RELOGIN_CONFIG_DIRS:
        restart_login_sessions(flow, signed_in_at)
    # One session per harness, started the moment sign-in lands (issue
    # #504). The sign-in pane only signs in; it never paired anything. Each
    # harness keeps its interactive default. A runtime env setting can
    # instead make the completed sign-in start the explicit server entry,
    # whose app-created conversations are intentionally not agent-box rows.
    if flow_id == "claude":
        daemon = claude_session_default() == "daemon"
        return ensure_harness_session(
            "claude", remote_control=True,
            remote_control_daemon=daemon,
            remote_control_server=daemon)
    if flow_id == "codex":
        return ensure_harness_session(
            "codex", remote_control=codex_session_default() == "daemon",
            remote_control_daemon=codex_session_default() == "daemon")
    if flow_id == "agy":
        # agy has no Remote Control wired up: an ordinary TUI session.
        return ensure_harness_session("agy", remote_control=False)
    return None


# ---------------------------------------------------------------------------
# Codex pairing API (issue #780)
#
# Defang Station pairs the Codex desktop and ChatGPT mobile apps from its own
# page, so the manual pairing code has to reach it as JSON instead of as text
# in a tmux pane. Codex's app-server exposes the primitives as experimental
# JSON-RPC over a WebSocket on a Unix socket; codex_rc_rpc() is the smallest
# client that speaks it (stdlib only: one HTTP/1.1 Upgrade, masked text
# frames).
#
# The code is a credential: whoever claims it controls this box's Codex. It
# lives in _codex_pairing in memory and is never logged, written to disk,
# put in an error string, or echoed to the pane.

CLAUDE_SESSION_DEFAULT_KEY = "AGENT_BOX_CLAUDE_SESSION_DEFAULT"
CODEX_SESSION_DEFAULT_KEY = "AGENT_BOX_CODEX_SESSION_DEFAULT"
CODEX_START_MIN_INTERVAL = 5.0
CODEX_CACHE_TTL = 2.0
CODEX_DAEMON_WAIT = 10.0
# How long a start may stay "starting" (no daemon yet) before it is "failed".
CODEX_STARTING_GRACE = 90.0
CODEX_DEVICE_LIMIT = 50
CODEX_ERROR_MAX = 200
CODEX_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
# A URL, a request id or a cf-ray in a server message is transport detail
# that belongs in a bug report, not on a card -- and a URL may carry a code.
CODEX_REDACT_RES = (
    re.compile(r"https?://\S+"),
    re.compile(r"(request-id|cf-ray)[:= ]+\S+", re.IGNORECASE),
    re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b"),
)


def session_default(key, harness):
    """"daemon" or "tui": what a finished sign-in of `harness` starts.

    Resolved profile first, then the env store (issue #1111). The profile is
    the default profile when it runs `harness`, else the starter profile named
    after the harness; the key is an ordinary profile env entry there. The
    env-store key stays as the fallback for boxes that already set it. The
    value is not a secret, so reading the one key is fine; nothing else is
    looked at. codex-remote-control.sh resolves the same order.
    """
    value = ""
    try:
        names = []
        pointer = read_default_pointer()
        if pointer:
            names.append(pointer)
        names.append(harness)
        for name in names:
            path = profile_path(name)
            if not os.path.exists(path):
                continue
            data = as_dict(load(path))
            if name == pointer and data.get("HARNESS") != harness:
                continue
            if data.get(key, "").strip():
                value = data[key]
                break
        else:
            value = as_dict(load(ENV_FILE)).get(key, "")
    except (OSError, ValueError):
        pass
    return "daemon" if value.strip() in ("daemon", "remote-control") else "tui"


def codex_session_default():
    """"daemon" or "tui": what a finished Codex sign-in starts. See
    session_default for where the value is read from."""
    return session_default(CODEX_SESSION_DEFAULT_KEY, "codex")


def claude_session_default():
    """"daemon" or "tui": what a finished Claude sign-in starts.

    The default stays the interactive TUI with its additive Remote Control
    flag. This opt-in mirrors AGENT_BOX_CODEX_SESSION_DEFAULT without
    reinterpreting existing Claude sessions after an update.
    """
    return session_default(CLAUDE_SESSION_DEFAULT_KEY, "claude")


def codex_redact(text):
    """One short line from a Codex error: its own message, no URLs, ids or
    anything shaped like a pairing code."""
    text = " ".join(str(text or "").split())
    # `... failed at `https://...`: HTTP 404 Not Found, request-id: ...,
    # body: {"detail":"..."}` -> keep the detail when there is one.
    found = re.search(r'"(?:detail|message)"\s*:\s*"([^"]+)"', text)
    if found:
        text = found.group(1)
    for rx in CODEX_REDACT_RES:
        text = rx.sub("[redacted]", text)
    return CONNECT_SECRET_RE.sub("[redacted]", text)[:CODEX_ERROR_MAX]


@@include-verbatim:lib/codex-pairing-errors.py@@


class CodexRpcError(Exception):
    """A control-socket call that failed. str() is already redacted."""

    def __init__(self, message):
        self.error_code = codex_pairing_error_code(message)
        super().__init__(codex_redact(message) or "request failed")


def _codex_recv_exact(sock, count):
    buf = b""
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise CodexRpcError("control socket closed")
        buf += chunk
    return buf


def _codex_ws_send(sock, data, opcode=1):
    data = data.encode("utf-8") if isinstance(data, str) else data
    size = len(data)
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + size.to_bytes(8, "big")
    mask = secrets.token_bytes(4)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def _codex_ws_recv(sock):
    """One complete text message; ping/pong/close handled on the way."""
    message = b""
    while True:
        b0, b1 = _codex_recv_exact(sock, 2)
        opcode, fin, size = b0 & 0x0F, b0 & 0x80, b1 & 0x7F
        if b1 & 0x80:
            raise CodexRpcError("control socket sent a masked frame")
        if size == 126:
            size = int.from_bytes(_codex_recv_exact(sock, 2), "big")
        elif size == 127:
            size = int.from_bytes(_codex_recv_exact(sock, 8), "big")
        if size > 4 * 1024 * 1024:
            raise CodexRpcError("control socket frame too large")
        data = _codex_recv_exact(sock, size)
        if opcode == 8:
            raise CodexRpcError("control socket closed")
        if opcode == 9:
            _codex_ws_send(sock, data, opcode=10)
            continue
        if opcode == 10:
            continue
        message += data
        if fin:
            return message.decode("utf-8", "replace")


def codex_rc_rpc(socket_path, method, params=None, timeout=10):
    """Call one experimental app-server method and return its result.

    Raises CodexRpcError with a redacted message. Handshake as the daemon's
    own client does it: initialize with experimentalApi, `initialized`, then
    the request. One connection per call keeps this stateless; callers cache.
    """
    deadline = time.monotonic() + timeout
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    try:
        conn.connect(socket_path)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        conn.sendall((
            "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % key).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(1024)
            if not chunk or len(buf) > 8192:
                raise CodexRpcError("control socket refused the upgrade")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        if b" 101" not in head.split(b"\r\n")[0] or rest:
            raise CodexRpcError("control socket refused the upgrade")

        def call(ident, name, args=None):
            request = {"jsonrpc": "2.0", "id": ident, "method": name}
            if args is not None:
                request["params"] = args
            _codex_ws_send(conn, json.dumps(request))
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise CodexRpcError("timed out waiting for " + name)
                conn.settimeout(left)
                reply = json.loads(_codex_ws_recv(conn))
                if not isinstance(reply, dict) or reply.get("id") != ident:
                    continue    # a notification, not our answer
                if "error" in reply:
                    detail = reply["error"]
                    raise CodexRpcError(
                        detail.get("message") if isinstance(detail, dict)
                        else detail)
                return reply.get("result")

        call(1, "initialize", {
            "clientInfo": {"name": "agent-box-settings", "version": "1"},
            "capabilities": {"experimentalApi": True}})
        _codex_ws_send(conn, json.dumps(
            {"jsonrpc": "2.0", "method": "initialized"}))
        return call(2, method, params)
    except (OSError, ValueError) as exc:
        raise CodexRpcError(
            "control socket unavailable (%s)" % exc.__class__.__name__)
    finally:
        conn.close()


# Everything below is guarded by _codex_lock. `rec` is the outstanding code,
# if any; the two caches keep a polling client from costing a WebSocket
# connection per request.
_codex_lock = threading.Lock()
_codex_pairing = {
    "manual_code": None, "environment_id": None, "expires_at": None,
    "claimed": False, "error": None, "error_code": None, "started_at": None,
    "last_start": 0.0, "last_poll": 0.0,
    # Bumped by every start and cancel. A start holds no lock while it waits
    # for the daemon, so it only writes its result if nothing superseded it:
    # otherwise a cancel in that window would be undone and the cancelled
    # credential would reappear.
    "gen": 0,
}
_codex_cache = {"status": None, "devices": None}


def codex_control_socket(flow):
    """The running daemon's control socket, or None. Starts nothing."""
    proc = connect_run(flow, ["app-server", "daemon", "version"], timeout=10)
    if proc is None or proc.returncode != 0:
        return None
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    path = info.get("socketPath") if isinstance(info, dict) else None
    if (isinstance(path, str) and info.get("status") == "running"
            and os.path.exists(path)):
        return path
    return None


def codex_cached(slot, fetch):
    """fetch() at most once per CODEX_CACHE_TTL; errors are cached too."""
    now = time.monotonic()
    with _codex_lock:
        hit = _codex_cache.get(slot)
    if hit and now - hit[0] < CODEX_CACHE_TTL:
        return hit[1]
    value = fetch()
    with _codex_lock:
        _codex_cache[slot] = (now, value)
    return value


def codex_status(flow):
    """("ok", status dict) | ("down", None) | ("error", CodexRpcError)."""
    def fetch():
        sock = codex_control_socket(flow)
        if sock is None:
            return ("down", None, None)
        try:
            return ("ok", codex_rc_rpc(sock, "remoteControl/status/read"), sock)
        except CodexRpcError as exc:
            return ("error", exc, sock)
    return codex_cached("status", fetch)


def codex_devices(sock, environment_id):
    def fetch():
        try:
            result = codex_rc_rpc(sock, "remoteControl/client/list", {
                "environmentId": environment_id,
                "limit": CODEX_DEVICE_LIMIT, "order": "desc"})
        except CodexRpcError as exc:
            return ([], str(exc))
        devices = []
        for item in (result or {}).get("data") or []:
            if not isinstance(item, dict) or not item.get("clientId"):
                continue
            devices.append({
                "client_id": item.get("clientId"),
                "display_name": item.get("displayName"),
                "device_type": item.get("deviceType"),
                "platform": item.get("platform"),
                "device_model": item.get("deviceModel"),
                "app_version": item.get("appVersion"),
                "last_seen_at": item.get("lastSeenAt"),
            })
        return (devices[:CODEX_DEVICE_LIMIT], None)
    return codex_cached("devices", fetch)


def codex_pairing_state(flow):
    """The GET body. Starts nothing: a box with no daemon and nothing
    outstanding costs one `codex login status` (cached) and one
    `daemon version`."""
    status = connect_status(flow) if flow["bin"] else (False, "")
    signed_in = bool(status and status[0])
    out = {"state": "signed_out", "server_name": None, "code": None,
           "expires_at": None, "error": None, "error_code": None, "devices": [],
           "devices_error": None}
    if status is None:
        out["state"] = "starting"
        return out
    if not signed_in:
        return out
    kind, info, sock = codex_status(flow)
    with _codex_lock:
        rec = dict(_codex_pairing)
    if kind == "ok":
        out["server_name"] = info.get("serverName")
        env_id = info.get("environmentId")
        if env_id:
            out["devices"], out["devices_error"] = codex_devices(sock, env_id)
    now = time.time()
    if rec["error"]:
        out.update(state="failed", error=rec["error"],
                   error_code=rec["error_code"])
    elif kind == "error":
        out.update(state="failed", error=str(info), error_code=info.error_code)
    elif kind == "down":
        began = rec["started_at"]
        if began is not None and time.monotonic() - began > CODEX_STARTING_GRACE:
            out.update(state="failed",
                       error="Codex remote control did not start")
        elif began is not None:
            out["state"] = "starting"
        else:
            out["state"] = "ready"
    elif info.get("status") == "errored":
        out.update(state="failed", error="Codex remote control reported an error")
    elif info.get("status") == "connecting":
        out["state"] = "starting"
    elif rec["claimed"]:
        out["state"] = "claimed"
    elif rec["manual_code"] is None:
        out["state"] = "ready"
    elif now >= (rec["expires_at"] or 0):
        out["state"] = "expired"
    else:
        # At most one pairing/status per CODEX_CACHE_TTL, and only here.
        claimed = False
        with _codex_lock:
            due = time.monotonic() - _codex_pairing["last_poll"] >= CODEX_CACHE_TTL
            if due:
                _codex_pairing["last_poll"] = time.monotonic()
        if due:
            try:
                answer = codex_rc_rpc(sock, "remoteControl/pairing/status",
                                      {"manualPairingCode": rec["manual_code"]})
                claimed = bool((answer or {}).get("claimed"))
            except CodexRpcError:
                claimed = False
        if claimed:
            with _codex_lock:
                if _codex_pairing["manual_code"] == rec["manual_code"]:
                    _codex_pairing.update(claimed=True, manual_code=None,
                                          expires_at=None)
                    _codex_cache["devices"] = None
            out["state"] = "claimed"
        else:
            with _codex_lock:
                now_claimed = _codex_pairing["claimed"]
            if now_claimed:
                out["state"] = "claimed"
            else:
                out.update(state="waiting", code=rec["manual_code"],
                           expires_at=rec["expires_at"])
    return out


def codex_pairing_start(flow):
    """POST .../pairing/start. Returns (http status, text)."""
    status = connect_status(flow)
    if not (status and status[0]):
        return 409, "Codex is not signed in."
    with _codex_lock:
        if time.monotonic() - _codex_pairing["last_start"] < CODEX_START_MIN_INTERVAL:
            return 429, "A pairing code was just requested. Wait a few seconds."
        _codex_pairing["last_start"] = time.monotonic()
        _codex_pairing.update(manual_code=None, environment_id=None,
                              expires_at=None, claimed=False, error=None,
                              error_code=None,
                              started_at=time.monotonic())
        _codex_pairing["gen"] += 1
        gen = _codex_pairing["gen"]
        _codex_cache["status"] = _codex_cache["devices"] = None
    try:
        # One rc session owns the daemon; the supervisor starts it within a
        # few seconds. Two would kill each other's daemon (issue #159).
        ensure_harness_session("codex", remote_control=True, only_rc=True,
                               raise_capacity=True)
    except SessionCapacityError as exc:
        with _codex_lock:
            if _codex_pairing["gen"] == gen:
                _codex_pairing["started_at"] = None
        return 503, str(exc)
    if codex_rc_session_crashed():
        # Its pane is a post-mortem shell, and nothing restarts that by
        # itself (issue #516): say so rather than time out on a daemon that
        # is not coming.
        with _codex_lock:
            if _codex_pairing["gen"] == gen:
                _codex_pairing["error"] = (
                    "The Codex remote control session crashed. Restart it "
                    "from the sessions list, then try again.")
        return 303, ""
    deadline = time.monotonic() + CODEX_DAEMON_WAIT
    while True:
        with _codex_lock:
            _codex_cache["status"] = None
        kind, info, sock = codex_status(flow)
        if kind == "ok" and info.get("status") == "connected":
            break
        if kind == "ok" and info.get("status") == "disabled":
            try:
                codex_rc_rpc(sock, "remoteControl/enable")
            except CodexRpcError:
                pass
        if time.monotonic() >= deadline:
            return 303, ""      # the GET says starting, then failed
        with _codex_lock:
            if _codex_pairing["gen"] != gen:
                return 303, ""  # cancelled or superseded while waiting
        time.sleep(0.5)
    try:
        result = codex_rc_rpc(sock, "remoteControl/pairing/start",
                              {"manualCode": True})
    except CodexRpcError as exc:
        with _codex_lock:
            if _codex_pairing["gen"] == gen:
                _codex_pairing["error"] = str(exc)
                _codex_pairing["error_code"] = exc.error_code
        return 303, ""
    code = (result or {}).get("manualPairingCode")
    with _codex_lock:
        if _codex_pairing["gen"] != gen:
            return 303, ""      # cancelled meanwhile: keep the code unseen
        if code:
            _codex_pairing.update(
                manual_code=code, expires_at=(result or {}).get("expiresAt"),
                environment_id=(result or {}).get("environmentId"))
        else:
            _codex_pairing["error"] = "Codex returned no manual pairing code"
    return 303, ""


def codex_rc_session_crashed():
    """True when every remote-control codex session is a post-mortem shell."""
    try:
        sessions, _ = load_sessions()
    except (RegistryUnreadable, RegistryBusy, OSError):
        return False
    rc = [s for s in sessions.values()
          if isinstance(s, dict) and s.get("agent") == "codex"
          and session_is_daemon(s)]
    return bool(rc) and all(crashed_status(s) is not None for s in rc)


def codex_pairing_cancel():
    with _codex_lock:
        _codex_pairing["gen"] += 1
        _codex_pairing.update(manual_code=None, environment_id=None,
                              expires_at=None, claimed=False, error=None,
                              error_code=None, started_at=None)


def codex_device_revoke(flow, client_id):
    """Returns (http status, text)."""
    kind, info, sock = codex_status(flow)
    if kind != "ok" or not info.get("environmentId"):
        return 404, "Codex remote control is not running."
    with _codex_lock:
        _codex_cache["devices"] = None
    devices, _ = codex_devices(sock, info["environmentId"])
    if client_id not in {d["client_id"] for d in devices}:
        return 404, "No such device."
    try:
        codex_rc_rpc(sock, "remoteControl/client/revoke", {
            "environmentId": info["environmentId"], "clientId": client_id})
    except CodexRpcError as exc:
        return 502, str(exc)
    with _codex_lock:
        _codex_cache["devices"] = None
    return 303, ""


def relogin_notice(flow_id):
    hit = _relogin_notices.get(flow_id)
    if not hit:
        return None
    if time.monotonic() - hit[0] > RELOGIN_NOTICE_TTL:
        _relogin_notices.pop(flow_id, None)
        return None
    return hit[1]


def connect_state(flow, keys=None, tmux_state=None):
    """What the card shows, derived from the CLI and the pane — never
    from anything the daemon stored."""
    flow_id = flow["id"]
    server_up, live = tmux_sessions() if tmux_state is None else tmux_state
    running = connect_pane(flow_id) in live
    status = connect_status(flow)
    connected, detail = status if status is not None else (False, "")
    url = code = error = qr = None
    if running:
        # A LIVE pane owns the card; the status answer does not get to
        # overrule it. Reaping a pane because the cached status still says
        # "connected" killed every "Sign in again" — the card says signed
        # in, which is exactly why the user pressed the button, so the
        # pane died within milliseconds of starting (caught by
        # connect.nix's cancel subtest: "claude stuck in idle").
        text = connect_capture(flow_id) or ""
        exited = CONNECT_EXIT_RE.search(text)
        if exited:
            # The CLI is done, and its exit code beats a cached status that
            # predates the exchange: a 0 means it believes the sign-in
            # worked, so hold the card there until a FRESH probe agrees
            # rather than flashing "Not signed in" at the moment of
            # success.
            if exited.group(1) != "0":
                state = "failed"
                error = connect_error(text)
            elif connected and connect_fresh(flow_id):
                connect_cancel(flow_id)
                running = False
                state = "connected"
                error = connect_signed_in(flow)
            else:
                connect_expire(flow_id)
                state = "exchanging"
        elif (connect_age(flow_id) or 0) > CONNECT_TTL:
            # Before the failure and success checks below: a CLI that does
            # not exit keeps its pane open on either screen, so only this
            # reaps an abandoned one.
            connect_cancel(flow_id)
            state = "expired"
        elif connect_stuck(flow, text):
            state = "failed"
            error = connect_error(text)
        elif (not flow.get("exits", True)
                and connect_signed_in_since_start(flow_id)):
            # A CLI that stays open after signing in (agy goes straight
            # into its TUI) never reaches the exit marker, so the status
            # probe is the only witness. Only a probe that STARTED after
            # the pane counts: an older "signed in" is about the login this
            # pane may be replacing.
            connect_cancel(flow_id)
            running = False
            state = "connected"
            connected = True
            error = connect_signed_in(flow)
        else:
            if flow["prompt_re"] is not None:
                connect_answer_prompt(flow, text)
            url = connect_trusted_url(text, flow["hosts"])
            code = connect_user_code(text, flow_id) if flow["show_code"] else None
            qr = connect_pairing_qr(text) if flow_id == "whatsapp" else None
            state = "waiting" if url or code or qr else "starting"
    elif os.path.exists(connect_done_path(flow_id)):
        # The pane already closed on a sign-in no render saw finish (issue
        # #751): finish it now, on a fresh probe that STARTED after the
        # marker was written, and stay "exchanging" until one has so the
        # page keeps polling. An older probe may predate the new login, and
        # its "not signed in" would throw the marker away.
        try:
            done_at = os.stat(connect_done_path(flow_id)).st_mtime
        except OSError:
            done_at = float("inf")
        with _connect_lock:
            began = _connect_probe_began.get(flow_id, 0.0)
        if connect_fresh(flow_id) and began >= done_at:
            if connected:
                state = "connected"
                error = connect_signed_in(flow)
            else:
                connect_claim_done(flow_id)
                state = "idle"
        else:
            connect_expire(flow_id)
            state = "exchanging"
    else:
        # "checking" is not "signed out": saying the latter before the CLI
        # has answered would invite a sign-in the box does not need.
        state = ("connected" if connected
                 else ("idle" if status is not None else "checking"))
    notice = _session_start_notices.get(flow_id)
    if connected and notice:
        sessions = read_sessions()
        if any(isinstance(s, dict) and s.get("agent") == flow_id
               for s in sessions.values()):
            _session_start_notices.pop(flow_id, None)
        else:
            error = notice
    keys = read_keys() if keys is None else keys
    shadow = [k for k in flow["shadow"] if k in keys]
    workspaces, workspace_configured = (
        defang_workspaces()
        if flow_id == "defang" and state == "connected"
        else ([], False)
    )
    return {
        "id": flow_id,
        "label": flow["label"],
        "note": flow["note"],
        "state": state,
        "detail": detail,
        "url": url,
        "code": code,
        "qr": qr,
        "error": error,
        # What the last completed sign-in did to the sessions already
        # running on it (issue #751). The settings page promotes this
        # transient result to its page-level banner; JSON clients get the
        # same feedback here.
        "notice": relogin_notice(flow_id) if state == "connected" else None,
        "needs_code": flow["needs_code"],
        # False means the CLI is not on this box yet, so the button offers
        # to fetch it first (issue #416). A card with neither an `attr` nor
        # a pinned expression can never be installed from here, so it
        # reports itself installed only when it really is.
        "installed": bool(flow["bin"]),
        "installable": bool(flow["attr"] or flow["expr"]),
        # No tmux server means no session to sign in from, and starting
        # one HERE is exactly what tmux_server_up() explains we must not
        # do — so the card says so instead of offering a dead button.
        "blocked": not server_up,
        "destructive": flow["destructive"],
        "shadow": shadow,
        "workspaces": workspaces,
        "workspace_configured": workspace_configured,
        # WhatsApp remains removable while its stored device is linked but
        # the bridge is still reconnecting. Other providers expose removal
        # once their own status command reports the connection live.
        "removable": flow["logout"] is not None and (
            connected or (flow_id == "whatsapp" and bool(detail))),
    }


def connect_flock_bin(server_path=None):
    """The flock an install runs under, or None (issue #1182).

    The settings daemon's own PATH is not the pane's and, on NixOS, does not
    carry util-linux, so look in the pane's PATH and the standard system
    locations too. None fails the card: an unlocked add could race the
    supervisor's profile repair, which is the bug the lock exists to stop.
    """
    candidates = [os.path.join(d, "flock")
                  for d in (server_path or "").split(os.pathsep) if d]
    candidates += list(CONNECT_FLOCK_FALLBACKS)
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def connect_nix_bin(server_path=None):
    """The nix an install runs with, resolved at USE (issue #544).

    The old fallback was the bare name "nix", left for the pane's shell to
    resolve. On a native box that never works: the pane's PATH is the tmux
    server's (see connect_server_path), which carries the agent profile and
    the distro's bin directories and NOT
    /nix/var/nix/profiles/default/bin, where a multi-user install puts nix.
    So every card that had to fetch its CLI first ran "nix: not found" —
    the install could not start at all, on any native box, for claude,
    codex and defang alike. An interactive shell finds nix there only
    because /etc/profile's nix-daemon.sh prepends that directory, and this
    script is run by a non-interactive `sh -c` that sources nothing.

    Order follows lib/agents.sh, which resolves the same binary for the
    supervisor's lazy install: the pin, then PATH (the pane's first, since
    that is the one the install will actually run under), then the two
    standard install layouts. Returning None is a real answer — the caller
    fails the card with something the operator can read, rather than
    emitting a script that cannot work.

    The pin is preferred but not TRUSTED - it goes through the same
    executable check as every other candidate, so a store path the garbage
    collector has since taken falls through to a nix that is really there
    rather than pinning the card to a script that cannot run. This is one
    place stricter than agents.sh, which takes its pin on faith: the shell
    has no cheap way to say "checked, and missing" other than the error it
    would print anyway, and this resolver does, so the operator gets "no
    nix on this box" instead of "nix: not found" from inside a pane.
    """
    candidates = [CONNECT_NIX_PIN] if CONNECT_NIX_PIN else []
    candidates += [os.path.join(entry, "nix")
                   for entry in (server_path or "").split(os.pathsep) if entry]
    found = shutil.which("nix")
    if found:
        candidates.append(found)
    candidates.extend(os.path.expanduser(p) for p in CONNECT_NIX_FALLBACKS)
    for candidate in candidates:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def connect_server_path():
    """The PATH a SESSION's pane gets, read off the tmux server.

    A pane this daemon creates inherits the tmux CLIENT's environment —
    ours — and this unit deliberately carries no agent PATH (coreutils,
    findutils, grep, sed, systemd; no git, no gh, no node). That is not a
    cosmetic difference: `gh auth login` shells out to `git` to set up the
    credential helper /etc/gitconfig configures for github.com, and with
    no git on PATH that step cannot run. gh asks "Authenticate Git with
    your GitHub credentials? (Y/n)" regardless of whether git is present
    (so PATH alone does not settle it — the daemon answers that keypress,
    see the github flow's prompt_re and agent-box#400); PATH is what lets
    the answer actually configure git rather than fail.

    The tmux server's global environment IS the agent unit's, so a pane
    started with it looks like the terminal the user would have used. Only
    PATH is lifted: the sign-in pane deliberately carries no session
    secrets (see `unset`), and the env store is the supervisor's job.
    """
    proc = tmux("show-environment", "-g", "PATH")
    if proc is None or proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        # "PATH=..." when set; "-PATH" when the server has it unset.
        if line.startswith("PATH="):
            value = line[len("PATH="):]
            return value or None
    return None


def connect_start(flow):
    """Start the flow's own sign-in command in its own tmux session."""
    flow_id = flow["id"]
    if connect_pane(flow_id) in live_sessions():
        # A listed pane is one of two things: a sign-in genuinely in
        # flight, or a FINISHED one still lingering in CONNECT_LINGER's
        # sleep (the wrapper holds the last screen readable after the CLI
        # exits). Only the first is idempotent. The second is a corpse: a
        # sign-in that FAILED (the provider's token endpoint 500'd, a
        # rejected code) would otherwise pin the card to "failed" and make
        # Start a no-op for the whole linger window, with no way to retry
        # (agent-box#400). Reap the corpse and start fresh; a pane with no
        # exit marker yet is still in flight, so leave it be.
        text = connect_capture(flow_id) or ""
        if not CONNECT_EXIT_RE.search(text) and not connect_stuck(flow, text):
            return connect_state(flow)      # in flight: idempotent
        connect_cancel(flow_id)
        for _ in range(50):                 # let tmux free the name (~1s max)
            if connect_pane(flow_id) not in live_sessions():
                break
            time.sleep(0.02)
    # A new sign-in: what the previous one restarted is no longer news,
    # and a marker it left unclaimed belongs to a login this one replaces.
    _relogin_notices.pop(flow_id, None)
    connect_claim_done(flow_id)
    if not tmux_server_up():
        state = connect_state(flow)
        state["state"] = "failed"
        state["error"] = ("No terminal session is running, so there is "
                          "nowhere to sign in from. Start a session first.")
        return state
    # Not installed yet (issue #416): fetch it first, in THIS pane, so the
    # download has somewhere visible to happen. The card is already
    # watching this pane, so progress and any failure land where the user
    # is looking rather than in a journal they cannot read.
    #
    # The binary it will land at is the same path connect_flows would have
    # resolved, so the sign-in half needs no special case.
    binary = flow["bin"]
    prelude = ""
    # Read before the prelude is built, not after: the install half needs
    # the same PATH the CLI half will run under, to resolve nix against it.
    server_path = connect_server_path()
    if not binary:
        if not flow["attr"] and not flow["expr"]:
            state = connect_state(flow)
            state["state"] = "failed"
            state["error"] = ("%s is not installed on this box, and cannot "
                              "be installed from here." % flow["label"])
            return state
        # Only the `attr` path needs a package source. A card with a pinned
        # expression does not, so it must not be failed for the lack of one
        # — the source selection below already prefers the expression, and
        # a guard that fired first would contradict it.
        if flow["attr"] and not flow["expr"] and not CONNECT_NIXPKGS:
            state = connect_state(flow)
            state["state"] = "failed"
            state["error"] = ("%s is not installed, and this box has no "
                              "package source configured to fetch it from."
                              % flow["label"])
            return state
        nix_bin = connect_nix_bin(server_path)
        if not nix_bin:
            state = connect_state(flow)
            state["state"] = "failed"
            state["error"] = ("%s is not installed, and no nix was found on "
                              "this box to install it with." % flow["label"])
            return state
        # An expression wins over an attr when a card somehow has both: it
        # is the PINNED one, and pinning is the only reason a card carries
        # an expression at all.
        if flow["expr"]:
            source = ["--file", flow["expr"], ""]
        else:
            source = ["%s#%s" % (CONNECT_NIXPKGS, flow["attr"])]
        binary = os.path.join(
            os.path.expanduser("~"), ".nix-profile", "bin", flow["binary"])
        # No --profile: naming ~/.nix-profile makes Nix treat it as a profile
        # BASE NAME and detach it from the state-dir profile (issue #1182).
        # A plain add follows ~/.nix-profile to the user's profile, which is
        # what the binary path above and a session's PATH look in. The add
        # runs under the harness install lock so the supervisor's profile
        # repair (lib/agents.sh) cannot swap the profile under it.
        # Chained with && and NOT "|| exit 1", which is what the card was
        # really hiding behind (issue #544): `exit` leaves the whole shell,
        # so a failed install skipped the exit marker AND the linger sleep
        # below. tmux then dropped the session within milliseconds,
        # connect_state found no pane, and the card fell back to "Not
        # installed" with error None — every install failure, whatever its
        # cause, looked exactly like the button doing nothing. Falling
        # through to the marker instead lets $? carry the install's own
        # status, so the card reaches "failed" and shows connect_error().
        home = os.path.expanduser("~")
        lock = os.path.join(home, ".local", "state", "agent-box", "jit",
                            "install.lock")
        flock_bin = connect_flock_bin(server_path)
        if not flock_bin:
            state = connect_state(flow)
            state["state"] = "failed"
            state["error"] = ("%s is not installed, and flock was not found "
                              "on this box to serialize the install with."
                              % flow["label"])
            return state
        locked = "%s %s " % (shlex.quote(flock_bin), shlex.quote(lock))
        prelude = (
            "mkdir -p %s; echo '[agent-box] fetching %s — first use on this "
            "box, this can take a few minutes'; NIXPKGS_ALLOW_UNFREE=1 %s%s "
            "profile add --impure %s && " % (
                shlex.quote(os.path.dirname(lock)),
                flow["label"],
                locked,
                shlex.quote(nix_bin),
                " ".join(shlex.quote(a) for a in source)))
    inner = " ".join(shlex.quote(a) for a in [binary] + flow["start"])
    if flow_id == "whatsapp":
        phone = re.sub(r"\D", "", as_dict(load(ENV_FILE)).get("LOCAL_WHATSAPP_PHONE", ""))
        if not 7 <= len(phone) <= 15:
            state = connect_state(flow)
            state["state"] = "failed"
            state["error"] = "Enter an international phone number to pair WhatsApp."
            return state
        inner = "LOCAL_WHATSAPP_PHONE=" + shlex.quote(phone) + " " + inner
    if flow["unset"]:
        inner = ("env " + " ".join("-u " + k for k in flow["unset"]) + " " + inner)
    inner = prelude + inner
    # The exit marker turns "the CLI is done" into something the state
    # machine can see, and the sleep keeps the final screen readable
    # until then. Both are shell-level, so no CLI has to cooperate.
    # A harness flow also leaves the completion marker (issue #751), so a
    # render that never sees this pane can still finish the sign-in.
    done = ""
    if flow_id in RELOGIN_CONFIG_DIRS:
        done = ' [ "$s" != 0 ] || { mkdir -p %s && : > %s; };' % (
            shlex.quote(CONNECT_DONE_DIR),
            shlex.quote(connect_done_path(flow_id)))
    # The marker BEFORE the exit line: a render that sees the line may kill
    # the pane at once, and the marker must already be there by then.
    script = "%s; s=$?;%s printf '\\n[agent-box] exit=%%s\\n' \"$s\"; sleep %d" % (
        inner, done, CONNECT_LINGER)
    # In the script, not `new-session -e PATH=...`: tmux honours -e for any
    # other variable but the pane's PATH comes from the CLIENT regardless
    # (measured on tmux 3.6a — an -e FOO reaches the pane while an -e PATH
    # beside it is dropped), and this client is the settings daemon.
    if server_path:
        script = "export PATH=%s; %s" % (shlex.quote(server_path), script)
    with _connect_lock:
        _connect_started[flow_id] = time.time()
    tmux("new-session", "-d", "-s", connect_pane(flow_id),
         "-x", str(flow.get("cols", CONNECT_COLS)), "-y", str(CONNECT_ROWS),
         script)
    return connect_state(flow)


def connect_answer_prompt(flow, text):
    """Press Enter for the user when the CLI is sitting on a keypress it
    waits for (gh's web flow does this before it starts polling).

    Answered from the pane's CURRENT tail on every render rather than in a
    bounded loop at start-up: the loop blocked the POST for its whole
    window and then gave up for good, so a CLI that took longer than that
    to print its prompt — a slow device-code request is all it takes — was
    left holding a keypress nobody would ever send, showing the user a URL
    and a code for a flow that had not started polling and never would.

    Only the last non-empty line is matched, so a prompt that has already
    been answered (its line is no longer the tail) is not answered twice,
    and one that is still waiting gets another keypress on the next poll.
    A flow whose prompt is a menu sets `prompt_lines` to match its last few
    lines instead; the menu is still gone from the tail once answered.
    """
    lines = [x for x in (text or "").splitlines() if x.strip()]
    tail = "\n".join(lines[-flow.get("prompt_lines", 1):])
    if not flow["prompt_re"].search(tail):
        return False
    tmux("send-keys", "-t", connect_target(flow["id"]), "C-m")
    return True


def connect_send_code(flow, code):
    """Type the code the user pasted into the pane, then submit it."""
    flow_id = flow["id"]
    if connect_pane(flow_id) not in live_sessions():
        return connect_state(flow)
    target = connect_target(flow_id)
    tmux("send-keys", "-t", target, "-l", code)
    time.sleep(CONNECT_ENTER_DELAY)
    tmux("send-keys", "-t", target, "C-m")
    return connect_state(flow)


def connect_cancel(flow_id):
    with _connect_lock:
        _connect_started.pop(flow_id, None)
    tmux("kill-session", "-t", "=" + connect_pane(flow_id))


def find_supervisor_pids():
    """PIDs of this user's session supervisor — the agent unit's main
    process (the shared src/supervisor.sh store script; issue #154 Phase 2
    made it user-independent, so the uid restriction below is what scopes
    the match to OUR unit). Matched by an argv element ending in
    "agent-box-supervisor"."""
    marker = "agent-box-supervisor"
    uid = os.getuid()
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.stat("/proc/" + entry).st_uid != uid:
                continue
            with open("/proc/%s/cmdline" % entry, "rb") as fh:
                argv = fh.read().split(b"\0")
        except OSError:
            continue  # process raced away
        if any(a.decode("utf-8", "replace").endswith(marker) for a in argv):
            pids.append(int(entry))
    return pids


def restart_all():
    """Bounce the WHOLE agent unit, no sudo needed: SIGTERM the
    supervisor (the unit's main process, our own uid). systemd then
    tears the session tree down and Restart=always brings the unit
    back with freshly read EnvironmentFiles — unit env is a
    start-time snapshot, so this is the lever that applies changes to
    host-configured environmentFiles (issue 89). Per-session restarts
    stay cheap: the spawn wrapper re-reads the user env file anyway.
    Dev rigs without the unit fall back to bouncing the sessions."""
    pids = find_supervisor_pids()
    if not pids:
        for name in read_sessions():
            if SESSION_RE.match(name):
                kill_session(name)
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            sys.stderr.write("restart_all: pid %d: %s\n" % (pid, exc))


# Custom domain (issue #1235). The primary address of the box is fixed by the
# root-owned config; this lets the user serve the same pages on a name of
# their own with no root. The daemon writes ONE Caddy snippet into the
# caddy-readable ~/sites backing dir and reloads caddy (the polkit grant that
# ~/sites already relies on). The snippet imports the (agent_box_ui) snippet
# of the generated Caddyfile, so the terminal, settings and downloads answer
# on the new name exactly as they do on the primary. The portal handover
# stays on the primary address.
SITES_DIR = os.environ.get("AGENT_BOX_SITES_DIR", "")
WEB_DOMAIN = os.environ.get("AGENT_BOX_WEB_DOMAIN", "")
WEB_ALIASES = [a.lower() for a in
               os.environ.get("AGENT_BOX_WEB_ALIASES", "").split(",") if a]
CUSTOM_DOMAIN_FILE = "agent-box-domain.caddy"
CUSTOM_DOMAIN_MARK = "# agent-box custom domain: "
_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_domain_lock = threading.Lock()


def normalize_custom_domain(raw):
    """The lower-case DNS name, or an error string beginning "!".

    Strict on purpose: the name is written into a Caddyfile, so anything but
    letters, digits, hyphens and dots is refused instead of escaped.
    """
    name = (raw or "").strip().lower().rstrip(".")
    if not name or len(name) > 253:
        return "!Enter a DNS name such as box.example.com."
    labels = name.split(".")
    if len(labels) < 2 or not all(_DOMAIN_LABEL.fullmatch(x) for x in labels):
        return ("!Use a DNS name with at least two parts, such as "
                "box.example.com. Letters, digits and hyphens only.")
    if labels[-1].isdigit():
        return "!An IP address is not a DNS name."
    if name == WEB_DOMAIN.lower() or name in WEB_ALIASES:
        return "!The box already serves %s." % name
    return name


def custom_domain_path():
    return os.path.join(SITES_DIR, CUSTOM_DOMAIN_FILE)


def read_custom_domain_file():
    """(text, error). text is None when the file is absent; error is a
    message when it exists but cannot be read, so callers refuse to replace
    it instead of crashing the page."""
    # O_NOFOLLOW: a dangling symlink is an entry that is not ours, not an
    # absent one. O_NONBLOCK: a named pipe with no writer must not hang the
    # page; the fstat below then refuses anything but a regular file.
    try:
        fd = os.open(custom_domain_path(),
                     os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, "%s cannot be read (%s)." % (
            CUSTOM_DOMAIN_FILE, exc.strerror or "not a regular file")
    try:
        with os.fdopen(fd, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, ("%s is not a regular file, so it was left "
                              "alone." % CUSTOM_DOMAIN_FILE)
            return handle.read(), ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, "%s cannot be read (%s)." % (
            CUSTOM_DOMAIN_FILE, getattr(exc, "strerror", None) or "not text")


def custom_domain_conflict(text):
    """Message when an existing file is not ours to replace or delete."""
    if text is not None and not text.startswith(CUSTOM_DOMAIN_MARK):
        return ("%s in ~/sites was not written by Settings, so it was left "
                "alone. Rename or remove it first." % CUSTOM_DOMAIN_FILE)
    return ""


def current_custom_domain():
    """The name in the snippet this daemon wrote, or "" when there is none."""
    text, _error = read_custom_domain_file()
    if not text or not text.startswith(CUSTOM_DOMAIN_MARK):
        return ""
    name = text.split("\n", 1)[0][len(CUSTOM_DOMAIN_MARK):]
    return name if normalize_custom_domain(name) == name else ""


def box_ipv4():
    """The IPv4 address the DNS record must point at, or "" if unknown."""
    try:
        socket.inet_aton(WEB_DOMAIN)
        return WEB_DOMAIN
    except OSError:
        pass
    try:
        return socket.gethostbyname(WEB_DOMAIN) if WEB_DOMAIN else ""
    except OSError:
        return ""


def private_web_domain():
    """True when the primary address is one no public CA validates: then the
    custom name must use caddy's own CA too, as the primary does."""
    try:
        ip = ipaddress.ip_address(WEB_DOMAIN)
    except ValueError:
        return False
    if ip.version != 4:
        return False
    # Explicit ranges, as the renderers use: `is_private` also covers the
    # documentation ranges, which are not what a box on a public IP is.
    return any(ip in ipaddress.ip_network(net) for net in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
        "127.0.0.0/8", "169.254.0.0/16"))


_DNS_ABSENT = {getattr(socket, n) for n in
               ("EAI_NONAME", "EAI_NODATA", "EAI_ADDRFAMILY")
               if hasattr(socket, n)}


def dns_points_here(name):
    """(ok, problem). Every A answer must be this box and no AAAA may exist:
    a stale record sends some clients (and the CA) to another server."""
    here = box_ipv4()
    found = {}
    for family, label in ((socket.AF_INET, "A"), (socket.AF_INET6, "AAAA")):
        try:
            infos = socket.getaddrinfo(name, 443, family, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            # Only a definite "no such record" counts as absence. A resolver
            # failure (timeout, SERVFAIL) proves nothing about the AAAA.
            if exc.errno not in _DNS_ABSENT:
                return False, ("The %s lookup failed (%s). Try again in a "
                               "moment." % (label, exc.strerror or exc))
            infos = []
        except OSError as exc:
            return False, ("The %s lookup failed (%s). Try again in a "
                           "moment." % (label, exc.strerror or exc))
        found[label] = sorted({info[4][0] for info in infos})
    if found["A"] != [here]:
        return False, ("DNS answered A: %s." % (", ".join(found["A"])
                                                or "nothing"))
    if found["AAAA"]:
        return False, ("Remove the AAAA record (%s); only the A record may "
                       "point at this box." % ", ".join(found["AAAA"]))
    return True, ""


def caddy_reload():
    """True when caddy accepted the new configuration. A reload of an invalid
    Caddyfile is refused and leaves the running configuration in place. The
    timeout outlasts systemd's own 90 s limit on the reload job, so the answer
    is the job's final result and not a guess."""
    # The bound path first: a native box's runtime ships no systemctl.
    systemctl = (SYSTEMCTL or shutil.which("systemctl")
                 or "/run/current-system/sw/bin/systemctl")
    try:
        proc = subprocess.run([systemctl, "reload", "caddy.service"],
                              check=False, capture_output=True, timeout=150)
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write("custom_domain: reload: %s\n" % exc)
        return False
    sys.stderr.write("custom_domain: reload rc=%d\n" % proc.returncode)
    return proc.returncode == 0


def _write_custom_domain(text):
    """Replace the snippet atomically; None removes it."""
    path = custom_domain_path()
    if text is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        return
    fd, tmp = tempfile.mkstemp(dir=SITES_DIR, prefix=".domain-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def custom_domain_snippet(name):
    tls = "internal_ca" if private_web_domain() else "acme_alpn_only"
    return (
        CUSTOM_DOMAIN_MARK + name + "\n"
        "# Written by Settings -> Maintenance -> Custom domain. Remove it\n"
        "# there, or delete this file and reload caddy.\n"
        + name + " {\n"
        "  import " + tls + "\n"
        "  import agent_box_ui\n"
        "}\n")


def _restore_custom_domain(previous):
    """True when the file is back as it was (or was never there)."""
    try:
        _write_custom_domain(previous)
    except OSError:
        return False
    return True


def set_custom_domain(raw):
    """(message, kind) for the page. Refuses a name whose DNS does not point
    at this box yet: asking Let's Encrypt for a certificate before that only
    burns its failed-validation quota."""
    if not SITES_DIR:
        return "Custom domains are not available on this box.", "error"
    name = normalize_custom_domain(raw)
    if name.startswith("!"):
        return name[1:], "error"
    ok, problem = dns_points_here(name)
    if not ok:
        return ("%s does not point at this box yet. Create the A record "
                "%s -> %s, wait for DNS, and try again. %s"
                % (name, name, box_ipv4() or "(unknown)", problem), "error")
    with _domain_lock:
        previous, error = read_custom_domain_file()
        error = error or custom_domain_conflict(previous)
        if error:
            return error, "error"
        try:
            _write_custom_domain(custom_domain_snippet(name))
        except OSError as exc:
            return "Could not write the Caddy snippet: %s." % exc.strerror, "error"
        if caddy_reload():
            if private_web_domain():
                return ("Caddy accepted %s. This box is on a private address, "
                        "so its certificate comes from Caddy's own CA and "
                        "browsers must trust it." % name, "ok")
            return ("Caddy accepted %s. HTTPS can take a few minutes to "
                    "become available while the certificate is issued."
                    % name, "ok")
        # Caddy refused the file (or is not reachable): put things back so a
        # later, unrelated reload cannot trip over it.
        if _restore_custom_domain(previous):
            return ("Caddy did not accept the new name, so nothing changed.",
                    "error")
        return ("Caddy did not accept the new name, and the old snippet "
                "could not be restored: %s is still the rejected one. Fix or "
                "delete it in ~/sites." % CUSTOM_DOMAIN_FILE, "error")


def clear_custom_domain(shown=None):
    """`shown` is the name the user's form displayed; when it is given and no
    longer matches, nothing is removed (another tab changed it)."""
    if not SITES_DIR:
        return "Custom domains are not available on this box.", "error"
    with _domain_lock:
        previous, error = read_custom_domain_file()
        error = error or custom_domain_conflict(previous)
        if error:
            return error, "error"
        if shown is not None and shown != current_custom_domain():
            return ("The custom domain changed since this page loaded. It is "
                    "now %s. Check it and press Remove again."
                    % (current_custom_domain() or "empty"), "error")
        try:
            _write_custom_domain(None)
        except OSError as exc:
            return "Could not remove the snippet: %s." % exc.strerror, "error"
        if caddy_reload():
            return "The custom domain is removed.", "ok"
        # Keep Remove available: the live config may still serve the name.
        if _restore_custom_domain(previous):
            return ("Caddy did not reload, so the name is still served. "
                    "Try Remove again.", "error")
    return ("The snippet is gone but Caddy did not reload; the name may "
            "still be served until the next reload.", "error")


def render_domain_row():
    if not SITES_DIR:
        return ""
    name = current_custom_domain()
    ip = box_ipv4()
    record = ("Create this DNS record at your DNS provider: <code>A</code> "
              "record for your name, pointing at <code>%s</code>. "
              % html.escape(ip)) if ip else ""
    if name:
        state = ("Serving <a href=\"https://%s/\">%s</a>. " %
                 (html.escape(name), html.escape(name)))
        clear = ("""<form method="post" action="%s/domain" data-native
              onsubmit="return confirm('Stop serving this name?');">
          <input type="hidden" name="action" value="clear">
          <input type="hidden" name="shown" value="%s">
          <button type="submit" class="btn danger-btn">Remove</button>
        </form>""" % (html.escape(BASE), html.escape(name)))
    else:
        state, clear = "", ""
    return """<li id="custom-domain">
        <span class="dz"><strong>Custom domain</strong>
        <span class="note">Serve this box on a name of your own, in addition
        to its main address. {state}{record}Saving checks that the name
        resolves to this box, then asks Caddy to accept it; the
        certificate is issued on the first visit. Sign-in through the portal
        stays on the main address.</span></span>
        <form method="post" action="{base}/domain" data-native>
          <input type="hidden" name="action" value="set">
          <input type="text" name="name" id="custom-domain-name" placeholder="box.example.com"
                 value="{value}" maxlength="253" spellcheck="false"
                 autocomplete="off" required>
          <button type="submit" class="btn" data-busy-label="Checking&hellip;">Save</button>
        </form>
        {clear}
      </li>""".format(state=state, record=record, base=html.escape(BASE),
                      value=html.escape(name), clear=clear)


def update_box():
    """Trigger the box update oneshot via the allowlisted sudo command.
    --no-block (baked into UPDATE_CMD) means this returns immediately;
    the rebuild may later restart this very daemon.
    """
    try:
        proc = subprocess.run(
            UPDATE_CMD.split(),
            check=False,
            capture_output=True,
        )
        # rc only — never log request bodies or command output wholesale.
        sys.stderr.write("update_box: trigger rc=%d\n" % proc.returncode)
    except OSError as exc:
        sys.stderr.write("update_box: %s\n" % exc)


def reboot_via_helper():
    """Ask the root reboot helper to sysrq-reboot. True when it accepted.

    Sends the one fixed request the helper understands. Nothing here reads
    the disk: the socket module is already imported and the helper is
    already running.
    """
    if not REBOOT_SOCKET:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(REBOOT_SOCKET)
            conn.sendall(b"REBOOT\n")
            answer = conn.recv(64).strip()
    except OSError as exc:
        sys.stderr.write("reboot_box: helper: %s\n" % exc)
        return False
    sys.stderr.write("reboot_box: helper answered %r\n" % answer[:32])
    return answer in (b"OK", b"BUSY")


def _run_reboot_cmd(result):
    try:
        proc = subprocess.run(REBOOT_CMD.split(), check=False,
                              capture_output=True)
        sys.stderr.write("reboot_box: trigger rc=%d\n" % proc.returncode)
        result.append(proc.returncode)
    except OSError as exc:
        sys.stderr.write("reboot_box: %s\n" % exc)


def reboot_box():
    """Trigger the reboot through the allowlisted sudo command, and when
    that cannot run (no disk to exec sudo from), through the root helper.

    The normal command runs in a worker thread and this function waits for
    it with a deadline. subprocess's own timeout is not enough: on a dying
    disk the fork/exec itself, or the wait after a kill, can block, and the
    helper would never be asked.

    The caller sends its HTTP response BEFORE calling this (see the
    /reboot route): --no-block returns immediately, but systemd starts
    stopping units at once, and this daemon is one of them — a response
    written afterwards can lose the race with its own socket going away.
    """
    result = []
    worker = threading.Thread(target=_run_reboot_cmd, args=(result,),
                              daemon=True)
    worker.start()
    worker.join(REBOOT_CMD_TIMEOUT_S)
    if result and result[0] == 0:
        return
    if worker.is_alive():
        sys.stderr.write("reboot_box: trigger did not finish in %ds\n"
                         % REBOOT_CMD_TIMEOUT_S)
    reboot_via_helper()


def reboot_pending():
    """What the distro says a reboot would apply: (pending, packages).

    Read, never inferred: `pending` is the existence of the marker file
    the package manager itself creates, and `packages` is the list it
    wrote beside it. A box that has never needed a reboot has neither
    file, which is not an error — it is the answer.
    """
    if not os.path.exists(REBOOT_REQUIRED):
        return False, []
    try:
        with open(REBOOT_REQUIRED + ".pkgs", encoding="utf-8") as fh:
            names = [line.strip() for line in fh if line.strip()]
    except OSError:
        names = []
    # Deduplicated (the file repeats a package that asked twice) and
    # capped: this is a one-line reason on a card, not a manifest.
    seen, packages = set(), []
    for name in names:
        if name not in seen and len(packages) < 6:
            seen.add(name)
            packages.append(name)
    return True, packages


def update_service_state():
    """Read-only state of the box update oneshot, for the UI progress
    line. Returns None when self-update is off (no unit wired) or
    systemctl is unavailable (dev rigs) — the caller then omits the
    update block. `since` is the run's monotonic start time (usec since
    boot, 0 if it never ran): the page captures it before triggering
    and waits for a strictly newer value, which is stable even though
    the rebuild may restart this daemon (same boot). No privilege
    needed — `systemctl show` is a world-readable query."""
    if not UPDATE_UNIT or not SYSTEMCTL:
        return None
    try:
        proc = subprocess.run(
            [SYSTEMCTL, "show", UPDATE_UNIT, "--property",
             "ActiveState,Result,ExecMainStartTimestampMonotonic"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    props = {}
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        props[key] = value
    try:
        since = int(props.get("ExecMainStartTimestampMonotonic", "0") or "0")
    except ValueError:
        since = 0
    return {
        "active": props.get("ActiveState", ""),
        "result": props.get("Result", ""),
        "since": since,
    }


def session_counts():
    """How many configured sessions are currently live — the signal the
    page watches to confirm a 'Restart all' has bounced and recovered.
    Stopped sessions are excluded on both sides: the supervisor will not
    bring them up, so counting them would hold 'live < configured' (and
    the page's restart spinner) open forever."""
    configured = [
        n for n, v in read_sessions().items()
        if SESSION_RE.match(n) and not v.get("stopped")
    ]
    live = live_sessions()
    return {
        "configured": len(configured),
        "live": sum(1 for n in configured if n in live),
    }


@@include:lib/resources.py@@


def status_payload():
    """Compact JSON the settings page long-polls for restart/update
    progress, and connectPoll checks before fetching the full page.
    Never includes secret values or command output."""
    payload = {"rev": REV, "sessions": session_counts()}
    update = update_service_state()
    if update is not None:
        payload["update"] = update
    if connect_flows():
        payload["connect_fp"] = connect_fingerprint()
    return payload


# --- Live session feed -----------------------------------------------
# Sessions change from outside whichever page you happen to be looking
# at: the agent-box-session CLI, an agent adding its own helper, a
# second browser tab, or the supervisor bringing a listed session up.
# Both pages used to learn about that from their OWN posts plus a short
# poll burst only, so anything else stayed invisible until a reload.
#
# {SESS_BASE}/sessions/events fixes that with a Server-Sent Events
# stream: one frame per change, carrying a fingerprint of the session
# state. The page compares it with what it last rendered and, when they
# differ, re-fetches itself and patches the tab bar / session list in
# place (the same swap its own form posts do). Only the digest crosses
# the stream — never session data, so nothing here can leak argv, cwd
# or env. Same route prefix as the rest of session CRUD, hence the same
# auth gate; ?poll=1 returns the fingerprint as plain JSON for clients
# that cannot hold a stream open.
EVENTS_TICK = 1.0         # how often the watcher samples session state
EVENTS_SLICE = 1.0        # how often a stream re-checks that its client is there
EVENTS_KEEPALIVE = 20.0   # comment frame so idle proxies keep the stream
EVENTS_MAX_STREAMS = 8    # a stream costs a thread; past this, clients poll
# Two more topics share the stream, each on its own clock, and a stream
# names the ones it wants (?topics=resources,connect). Without the
# parameter it gets "sessions" alone, which is all an older page knew.
#
#   resources - the Resource usage panel's numbers, sent whole (host
#               readings only, the same JSON {BASE}/resources answers).
#               Replaces the page's 5s poll of that route.
#   connect   - the sign-in cards' fingerprint (connect_fingerprint()).
#               Replaces the 2.5s {BASE}/status poll a busy card ran.
#
# connect_state() is not a pure read: it answers a CLI's prompt, reaps a
# finished pane and expires a stale one. So it is sampled only while a sign-in
# is in flight, which is when the poll it replaces used to run: a render that
# shows a busy card opens a CONNECT_ACTIVE window, a sample that still finds
# one busy extends it, and once every card has settled sampling stops.
EVENTS_TOPICS = ("sessions", "resources", "connect", "chat")
EVENTS_RESOURCES_TICK = 5.0
EVENTS_CONNECT_TICK = 2.5
EVENTS_CONNECT_ACTIVE = 15.0


def session_view():
    """The session state the pages actually render: order, name, agent,
    working directory, live-or-starting, stopped, died.

    Deliberately not the whole of sessions.json — the supervisor still
    mirrors its bookkeeping into that file for one release (hasRun,
    boxSessionId, clearing initialPrompt on first spawn; issue #282) and
    those rewrites must not read as a change worth re-rendering for.
    """
    entries = {n: v for n, v in read_sessions().items() if SESSION_RE.match(n)}
    live = live_sessions()
    return [
        [
            name,
            str(entries[name].get("agent") or "?"),
            str(entries[name].get("workingDirectory") or ""),
            name in live,
            bool(entries[name].get("stopped")),
            # A crash changes no other field here -- the pane stays live and
            # nothing is stopped -- so without this the feed would never push
            # the frame that repaints the row as Died (issue #516).
            crashed_status(entries[name]),
        ]
        for name in entries
    ]


SESSION_ORIGINS = ("user", "sign_in", "pairing", "webhook", "agent")


def session_list_payload():
    """The GET {SESS_BASE}/sessions/list answer (issue #787): every listed
    session as metadata a portal can show, plus the box's own capacity
    arithmetic.

    An allow-list, not a filter: each row is built field by field, so a
    field added to sessions.json later (argv, env, prompts, transcript ids)
    cannot leak here by being there. Same line /sessions/events draws.
    Raises SessionCapacityError when the limit cannot be read and
    RegistryUnreadable when the registry cannot.
    """
    # load_sessions, not read_sessions: an unreadable registry is an error
    # for a portal, not an empty list (RegistryUnreadable is the caller's 503).
    sessions = {n: v for n, v in load_sessions()[0].items()
                if SESSION_RE.match(n) and isinstance(v, dict)}
    live = capacity_live_checked()
    capacity = capacity_check(sessions, [], live=live)
    limit = capacity["max"]
    pending = {n for n, e in sessions.items() if e.get("stopped") is not True}
    died = {n for n, e in sessions.items() if crashed_status(e) is not None}
    # The same admission order capacity_check's spawn branch uses: a pending
    # name past the free slots is queued, not starting.
    unmetered = capacity_unmetered(sessions, live)
    admitted = live | unmetered | set(
        sorted(pending - live - unmetered)[
            :max(0, limit - len(live - unmetered))])
    rows = []
    for name, entry in sessions.items():
        if entry.get("stopped") is True:
            state = "stopped"
        elif name in died and name in live:
            state = "died"
        elif name in live:
            state = "running"
        elif name in admitted:
            state = "starting"
        else:
            state = "queued"
        origin = entry.get("origin")
        hook = entry.get("hook")
        if not (isinstance(hook, dict) and isinstance(hook.get("source"), str)
                and isinstance(hook.get("repository"), str)):
            hook = None
        rc_name = entry.get("remoteControlName")
        cwd = entry.get("workingDirectory")
        created = entry.get("createdAt")
        rows.append({
            "name": name,
            "agent": str(entry.get("agent") or "?"),
            "profile": entry["profile"] if isinstance(entry.get("profile"), str) else None,
            "state": state,
            "exit_status": crashed_status(entry) if state == "died" else None,
            "origin": origin if origin in SESSION_ORIGINS else None,
            "remote_control": entry.get("remoteControl") is not False,
            "remote_control_daemon": session_is_daemon(entry),
            "remote_control_server": entry.get("remoteControlServer") is True,
            "remote_control_name": rc_name if isinstance(rc_name, str) else None,
            "working_directory": cwd if isinstance(cwd, str) and cwd else os.path.expanduser("~"),
            "ephemeral": entry.get("ephemeral") is True,
            "created_at": created if isinstance(created, int) and not isinstance(created, bool) else None,
            "hook": ({"source": hook["source"], "repository": hook["repository"]}
                     if hook else None),
        })
    return {"ok": True,
            "capacity": {"used": capacity["used"], "limit": limit},
            "sessions": rows}


def session_fingerprint():
    """Short digest of session_view(): the token the feed pushes and the
    page compares against the state it was rendered from."""
    raw = json.dumps(session_view(), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def connect_busy(states):
    """True while any sign-in card is mid-flow (its pane is live, or its
    exchange is still unconfirmed): the states the page keeps watching."""
    return any(
        s["state"] in ("starting", "waiting", "checking", "exchanging")
        for s in states)


def connect_sample():
    """(fingerprint, busy) of every sign-in card, sharing one env read and
    one `tmux list-sessions` between them as render_connect() does."""
    flows = connect_flows()
    if not flows:
        return "", False
    keys = read_keys()
    tmux_state = tmux_sessions()
    states = [connect_state(flow, keys=keys, tmux_state=tmux_state)
              for flow in flows]
    return connect_fingerprint(states), connect_busy(states)


def parse_topics(value):
    """The topics one stream asked for; "sessions" when it named none."""
    wanted = tuple(t for t in EVENTS_TOPICS
                   if t in re.split(r"[\s,]+", value or ""))
    return wanted or ("sessions",)


class SessionWatcher:
    """One sampler thread shared by every open stream.

    A sample forks `tmux list-sessions`, so sampling per client would
    scale with open browser tabs; instead a single thread samples while
    at least one stream is connected and hands them all the same
    values through a condition variable. With nothing connected the
    thread exits, so an idle box spawns nothing at all.

    `values` maps each topic to the frame payload last sampled for it
    ("" until the first sample). `seq` moves whenever any of them changes;
    each stream remembers what it last sent per topic and sends only the
    topics it follows that moved. A topic nobody follows is not sampled.
    """

    def __init__(self):
        self.cond = threading.Condition()
        self.values = {topic: "" for topic in EVENTS_TOPICS}
        self.seq = 0
        self.streams = 0
        self.wants = {topic: 0 for topic in EVENTS_TOPICS}
        self.connect_until = 0.0
        self.thread = None

    @property
    def fingerprint(self):
        return self.values["sessions"]

    def subscribe(self, topics=("sessions",)):
        """Reserve a stream slot. Returns (sequence, values) to start
        from, or None when EVENTS_MAX_STREAMS are already open. A value is
        empty until the first sample of its topic lands."""
        with self.cond:
            if self.streams >= EVENTS_MAX_STREAMS:
                return None
            self.streams += 1
            for topic in topics:
                self.wants[topic] += 1
            if self.thread is None:
                self.thread = threading.Thread(target=self._sample, daemon=True)
                self.thread.start()
            return self.seq, dict(self.values)

    def release(self, topics=("sessions",)):
        with self.cond:
            self.streams -= 1
            for topic in topics:
                self.wants[topic] -= 1

    def wait(self, seq, timeout):
        """Block until a value changes or timeout expires, then return
        (sequence, values). An unchanged sequence means the caller timed
        out and should send a keep-alive."""
        with self.cond:
            if self.seq == seq:
                self.cond.wait(timeout)
            return self.seq, dict(self.values)

    def connect_active(self):
        """A sign-in is in flight: sample the cards for the next
        EVENTS_CONNECT_ACTIVE seconds. Cheap, and safe to call from any
        render; it starts nothing when no stream follows the cards."""
        with self.cond:
            self.connect_until = time.monotonic() + EVENTS_CONNECT_ACTIVE

    def _sample(self):
        next_resources = next_connect = 0.0
        while True:
            with self.cond:
                if not self.streams:
                    # Last stream left: stop sampling. Holding the lock
                    # across the check makes this safe against a
                    # subscribe() racing in to start a fresh thread.
                    self.thread = None
                    return
                want_sessions = self.wants["sessions"] > 0
                want_resources = self.wants["resources"] > 0
                want_chat = self.wants["chat"] > 0
                want_connect = (self.wants["connect"] > 0
                                and time.monotonic() < self.connect_until)
            updates = {}
            if want_sessions:
                updates["sessions"] = session_fingerprint()
            # The web chat's log: a stat() per tick, only while an open app
            # follows it. The app re-fetches what is new when this moves.
            if want_chat:
                updates["chat"] = json.dumps({"fp": chat_fingerprint()})
            now = time.monotonic()
            # A failure in either extra topic must not end this thread: it
            # would stay registered as running and no stream would ever
            # hear of a session change again.
            if want_resources and now >= next_resources:
                next_resources = now + EVENTS_RESOURCES_TICK
                try:
                    updates["resources"] = json.dumps(
                        resources_payload(), sort_keys=True,
                        separators=(",", ":"))
                except Exception:
                    pass
            if want_connect and now >= next_connect:
                next_connect = now + EVENTS_CONNECT_TICK
                try:
                    fingerprint, busy = connect_sample()
                    updates["connect"] = json.dumps(
                        {"fp": fingerprint}, separators=(",", ":"))
                    if busy:
                        self.connect_active()
                except Exception:
                    pass
            with self.cond:
                changed = {topic: value for topic, value in updates.items()
                           if value != self.values[topic]}
                if changed:
                    self.values.update(changed)
                    self.seq += 1
                    self.cond.notify_all()
            time.sleep(EVENTS_TICK)


WATCHER = SessionWatcher()


# The helper's exit code for "the new password WAS saved but Caddy's reload
# failed": distinct from 5, which means nothing was replaced.
PASSWORD_REPLACED_RELOAD_FAILED = 6


def change_password(previous, new):
    """Ask the root helper to verify and rotate the web credentials.

    Return 0 on success, 2 for a wrong current password,
    PASSWORD_REPLACED_RELOAD_FAILED when the password was saved but the
    reload failed, and another nonzero value for an operational failure. Passwords cross sudo on
    stdin only; neither argv, the environment nor the journal sees them.
    """
    try:
        proc = subprocess.run(
            PASSWORD_CMD.split(),
            input=json.dumps({"previous": previous, "new": new}),
            text=True,
            check=False,
            capture_output=True,
        )
        sys.stderr.write("change_password: helper rc=%d\n" % proc.returncode)
        return proc.returncode
    except OSError as exc:
        sys.stderr.write("change_password: %s\n" % exc)
        return 5


# The mascot (issue #185): a potato wired to an aperture optic. Embedded
# from docs/potato.svg at assemble time, so the landing page and a live
# box cannot drift to two different marks — that file is the one source,
# this is the only copy of it that can ship (a deployed box fetches the
# module as a SINGLE file, so it cannot serve a sibling asset).
#
# Whimsy belongs on human surfaces only: nothing about the mascot goes
# near the agent's spawn preamble, where it would cost tokens on every
# session and read as an instruction.
POTATO_SVG = """\
@@include:../../docs/potato.svg@@
"""
# ... and as a favicon. Inline data: URI rather than a route, so the page
# stays self-contained and the tab icon needs no second request. Before
# this the workspace tab was blank, which made several open boxes
# indistinguishable.
FAVICON = "data:image/svg+xml," + urllib.parse.quote(POTATO_SVG)

# Page skeleton. HEAD_TPL and BODY go through str.format (hence no
# literal braces in them); STYLE and SCRIPT are plain strings so CSS/JS
# braces need no doubling. The layout mirrors GitHub's environment-
# secrets settings: section header with an action button on the right,
# then a bordered table (header row + one row per item) with icon
# buttons per row. SCRIPT is progressive enhancement only — without JS
# the plain form POST + 303 redirect flow still works, the add/edit
# forms just render expanded.
HEAD_TPL = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="agent-box-events" content="{events}" data-fp="{fp}">
<meta name="agent-box-sk" content="{sk}">
<meta name="agent-box-oidc" content="{oidc}">
<link rel="icon" href="{favicon}">
<title>{title}</title>
"""

STYLE = """<style>
  @@include:settings.css@@
</style>
"""

# This page is deliberately self-contained: it is the response after a
# browser cancels a Basic-auth prompt, so no authenticated asset can be
# assumed to load. Keep its palette and type scale aligned with the settings
# and workspace pages without making a second request.
AUTH_REQUIRED_BODY = """<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><meta name='robots' content='noindex'><title>Sign in required - Agent Box</title><body style='margin:0;min-height:100vh;background:#0d1117;color:#e6edf3;font:14px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif'><main style='max-width:720px;margin:0 auto;padding:32px 20px 48px'><section style='margin:28px 0;padding:20px;border:1px solid #30363d;border-radius:8px;background:#161b22'><p style='margin:0 0 4px;color:#8b949e;font-size:13px'>Agent Box</p><h1 style='margin:0 0 4px;font-size:24px;font-weight:600'>Sign in required</h1><p style='margin:0;color:#8b949e;font-size:13px'>Reload this page to sign in.</p><p id='pk' hidden style='margin:12px 0 0;font-size:14px'><a id='pka' style='color:#58a6ff'>Sign in with a passkey</a></p><script>var p=location.pathname.split('/')[1],u='/'+p+'/auth/passkey/';document.getElementById('pka').href=u+'?next='+encodeURIComponent(location.pathname+location.search);p&&fetch(u+'?probe=1').then(r=>r.ok&&(document.getElementById('pk').hidden=false,/[?&]pw=1/.test(location.search)||top!=self||!r.headers.get('X-Passkey-Local')||location.replace(document.getElementById('pka').href)))</script></section></main></body></html>"""

# The portal link (issue #937) the Caddy 401 page carries too, for a revoked
# or expired portal session: forward_auth passes this daemon's refusal
# through without Caddy's own error handler. Only the issuer's origin is
# linked, and only when it is a plain http(s) origin.
_PORTAL_ORIGIN_RE = (
    r"(https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])"
    r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|"
    r"[1-5]?[0-9]{1,4}))?)")
# Same rules as the Caddy page (portal_hint / portalHint): a configured
# return URL keeps its path, query and fragment; unset falls back to the
# issuer's origin. Anything that could escape the attribute is refused.
if PORTAL_REDIRECT_URL:
    _PORTAL_TARGET = (PORTAL_REDIRECT_URL if re.fullmatch(
        _PORTAL_ORIGIN_RE
        + r"(?:[/?#][-A-Za-z0-9._~:/?#@!$&()*+,;=%]*)?",
        PORTAL_REDIRECT_URL) else "")
else:
    _m = re.fullmatch(_PORTAL_ORIGIN_RE + r"(?:[/?#].*)?", PORTAL_ISSUER)
    _PORTAL_TARGET = _m.group(1) if _m else ""
if _PORTAL_TARGET:
    AUTH_REQUIRED_BODY = AUTH_REQUIRED_BODY.replace(
        "</section>",
        "<p style='margin:12px 0 0;font-size:14px'><a href='%s' "
        "style='color:#58a6ff'>Open this box from your portal page</a></p>"
        "</section>" % html.escape(_PORTAL_TARGET, quote=True))

# Shared by the settings-page and workspace add forms so their layout,
# accessibility, and autocomplete behaviour cannot drift apart.
NEW_SESSION_FIELDS_TPL = """<div class="row new-session-row">
  <select id="profile-picker" name="profile" aria-label="Profile" required
          title="Profile: saved assistant, model, reasoning level and instructions">{profiles}</select>
  <span class="cwd-control">
    <label for="new-session-cwd">Starting folder</label>
    <span class="combo">
      <input id="new-session-cwd" type="text" name="cwd" value="~" class="cwd"
             placeholder="~" autocomplete="off" autocapitalize="off"
             autocorrect="off" spellcheck="false"
             data-dir-input data-dir-base="{action_base}"
             aria-label="Starting folder" aria-autocomplete="list"
             title="Starting folder (defaults to your home folder)">
      <ul class="ac" hidden></ul>
    </span>
  </span>
  <button type="submit" class="btn">Add session</button>
</div>
<p class="note">The profile decides which assistant runs, and its model,
reasoning level and instructions. Choose where the session starts too: the
default is your home folder (<code>~</code>).</p>
<div class="row prompt-row">
  <textarea name="prompt" rows="2"
            placeholder="starting task (optional) &mdash; what this session should work on first"></textarea>
</div>"""

# The session manager <section> on the settings page (every user,
# including the primary one — the HOME root page is the tabbed
# terminal workspace, not a manager). {action_base} is SESS_BASE, so
# the forms post to wherever the session routes actually live; the
# hidden back=settings field makes their redirects land back here
# rather than on SESS_PAGE (issue #119).
SESSIONS_SECTION_TPL = """<section>
    <div class="sec-head">
      <h2 id="sessions">Sessions<a class="heading-anchor" href="#sessions" aria-label="Copy link to Sessions" title="Copy link to Sessions"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
      <button type="button" class="btn" data-toggle="session-editor">Add session</button>
    </div>
    <p class="note">Each session opens a separate terminal tab for an AI
    assistant or shell. New sessions are usually ready within a few seconds.
    Select one to open it.</p>
    <div id="session-editor" class="editor">
      <form method="post" action="{action_base}/sessions/add">
        <input type="hidden" name="back" value="settings">
        {new_session_fields}
      </form>
    </div>
    <div id="sessions-list">{sessions}</div>
  </section>"""

# The agent-profiles panel (issue #321, step 5), settings page only — like
# the webhook panel, the workspace root is a terminal and not a manager.
#
# It sits directly UNDER Sessions on purpose: a profile has no life of its
# own, it is a thing you pick in the row above, and the two panels read in
# the order the work happens. The note says which way the override runs,
# because the session row now has two controls that both name a harness.
# The secrets half of the Add profile form, drawn only when the box has a
# secret broker. Same split as the edit pane: harness environment above, secrets
# for tools here. Values reach the broker after the profile file is written.
NEW_PROFILE_SECRETS = """<div class="kv-head">
          <p class="sub-head">Secrets for tools</p>
          <button type="button" class="btn" data-kv-add="secret" data-kv-stage>Add</button>
        </div>
        <p class="note">Optional. Values the assistant never sees. It can only
        ask a tool (<code>exec_with_secrets</code>) to run one command with
        chosen secrets. A name can be a secret or a harness setting, not both.</p>
        <ul class="tbl subs" data-kv-list="secret" hidden></ul>"""

# One dialog for every add/edit of a harness setting or secret, the way
# GitHub's "environment secrets" pane does it: a single Add button in the
# section header, edit and delete beside each name, and a name/value popup.
# settings.js points the form at the right endpoint, or stages the row in the
# Add profile form. The row template there is what a staged row looks like.
def kv_dialog_html(base):
    return (
        f'<dialog id="kv-dialog" class="kv-dialog" data-base="{base}">'
        f'<form method="post" id="kv-form">'
        f'<h3 data-kv-title></h3>'
        f'<input type="hidden" name="name">'
        f'<label>Name<input type="text" name="key" required '
        f'pattern="[A-Za-z_][A-Za-z0-9_]*" autocomplete="off" '
        f'spellcheck="false" placeholder="NAME"></label>'
        f'<label>Value<input type="password" name="value" data-kv-env '
        f'autocomplete="off" placeholder="value">'
        f'<textarea name="value" class="secret-value" rows="3" data-kv-secret '
        f'spellcheck="false" autocomplete="off" placeholder="value" hidden '
        f'disabled></textarea></label>'
        f'<div class="row kv-actions">'
        f'<button type="button" class="btn" data-kv-cancel>Cancel</button>'
        f'<button type="submit" class="btn">Save</button></div>'
        f'</form>'
        f'<template id="kv-row-tpl"><li data-kv-staged>'
        f'<span class="nm">{ICON_LOCK}<code></code></span>'
        f'<span class="acts">'
        f'<button type="button" class="icon" data-kv-edit aria-label="Edit" '
        f'title="Edit">{ICON_PENCIL}</button>'
        f'<button type="button" class="icon idanger" data-kv-del '
        f'aria-label="Remove" title="Remove">{ICON_TRASH}</button></span>'
        f'</li></template></dialog>')


PROFILES_SECTION_TPL = """<section>
    <div class="sec-head">
      <h2 id="profiles">Profiles<a class="heading-anchor" href="#profiles" aria-label="Copy link to Profiles" title="Copy link to Profiles"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
      <button type="button" class="btn" data-toggle="profile-editor">Add profile</button>
    </div>
    <p class="note">Profiles save how an assistant should start, including
    its model, reasoning level and extra instructions. Choose one when adding
    a session or use one for sessions started automatically. Changes apply
    only to new sessions.</p>
    <div id="profile-editor" class="editor">
      <form method="post" action="{base}/profiles/set">
        <div class="row profile-row">
          <input type="text" name="name" placeholder="profile name" class="pname"
                 pattern="[A-Za-z0-9_-]{{1,64}}" maxlength="64" required autocomplete="off"
                 aria-label="Profile name"
                 title="Letters, digits, underscore and hyphen; at most 64 characters">
          <select name="HARNESS" aria-label="Assistant" required>{harnesses}</select>
          <span class="combo">
            <input type="text" name="MODEL" placeholder="model (optional)"
                   class="pmodel" autocomplete="off" spellcheck="false"
                   aria-label="Model" aria-autocomplete="list" data-model-input>
            <ul class="ac" hidden></ul>
          </span>
          <select name="EFFORT" aria-label="Reasoning level">{effort}</select>
        </div>
        <div class="row prompt-row">
          <textarea name="SYSTEM_PROMPT" rows="2" spellcheck="false"
                    placeholder="instructions (optional) &mdash; used for every session with this profile"></textarea>
        </div>
        <div class="kv-head">
          <p class="sub-head">Harness environment</p>
          <button type="button" class="btn" data-kv-add="env" data-kv-stage>Add</button>
        </div>
        <p class="note">Optional variables the assistant itself starts with:
        API keys, endpoint URLs and other settings that control how it runs.
        The assistant and every tool it runs can read them.</p>
        <ul class="tbl subs" data-kv-list="env" hidden></ul>
        {new_secrets}
        <p class="note">Saving a profile with the same name updates it.
        Leave an optional launch field blank to remove its current value.
        Sessions under the same account can access one another&rsquo;s values;
        profiles do not separate trusted and untrusted work.</p>
        <div class="row profile-actions">
          <button type="submit" class="btn">Save</button>
        </div>
      </form>
    </div>
    <div id="profiles-list">{profiles}{modelhints}</div>
    {kv_dialog}
  </section>"""

# The webhook panel (issue #227), settings page only: the workspace root
# is a terminal, not a manager. Hidden entirely when the box serves no
# webhook receiver. Two halves, in the order the work happens: the
# endpoint a sender has to be pointed at, then the standing watches a
# delivery starts a session from. A session's OWN subscriptions are in
# neither — they fold open under that session's row in the panel above.
#
# Called "Webhook", not "Standing watches": the panel now answers "where
# do deliveries come in" as well as "what do they start", and the list's
# own header still says which of the two it is.
WEBHOOKS_SECTION_TPL = """<section>
    <div class="sec-head">
      <h2 id="automations">Automations<a class="heading-anchor" href="#automations" aria-label="Copy link to Automations" title="Copy link to Automations"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    </div>
    <div id="webhook-endpoint">{endpoint}</div>
    <p class="note">Automatic session rules start a new session when a
    matching event arrives. Event notifications sent to existing sessions
    appear under Sessions above. Changes apply to the next event.</p>
    <div id="webhooks-list">{webhooks}</div>
  </section>"""

# What stands in for the panel when there is no panel (#425). One heading
# and one sentence: an operator who came here looking for the webhook
# section finds it, and finds out in the same glance whether the feature
# is off or the box is wrong. See webhook_unavailable() for the states.
WEBHOOK_UNAVAILABLE_TPL = """<section>
    <div class="sec-head">
      <h2 id="automations">Automations<a class="heading-anchor" href="#automations" aria-label="Copy link to Automations" title="Copy link to Automations"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    </div>
    <p class="note">{text}</p>
  </section>"""

# The endpoint half. Its own note, so the whole thing can be left out on a
# box that serves no endpoint (no AGENT_BOX_WEBHOOK_URL) without leaving a
# paragraph pointing at a URL that is not there.
#
# What a webhook IS, in plain words and without assuming GitHub: the
# receiver verifies an HMAC over the body and nothing else, so a repo, a
# CI system, a payment processor and a home-grown script are all the same
# kind of sender to this box. Shared by both states below, because the
# answer must not depend on whether a sender happens to be set up yet.
WEBHOOK_LEAD = ("Connect GitHub or another service so agent-box can respond "
                "when something happens &mdash; for example, when a review "
                "is submitted or a build finishes.")

# The table is for senders that ARE set up. Everything a reader needs in
# order to make sense of the rows goes in this paragraph above it, never
# in a row of its own: `.tbl li` is a flex row, so prose dropped into the
# list is laid out as though its sentences were columns.
WEBHOOK_ENDPOINT_TPL = """<p class="note">%s To connect GitHub, copy the
    webhook URL and secret below into the repository's Settings &rarr;
    Webhooks &rarr; Add webhook page. Select <code>application/json</code>
    as the content type. Both values are required.</p>
    {rows}""" % WEBHOOK_LEAD

# No sender configured: no table at all, because an empty one is a header
# over a paragraph of prose. The command NAMES its source rather than
# leaning on the `github` default — the panel is source-neutral, and a
# reader connecting Stripe should not have to discover that the argument
# exists.
WEBHOOK_ENDPOINT_EMPTY_TPL = """<p class="note">%s</p>
    <p class="note">No service is connected yet. To add one, open a session
    and run <code>agent-box-webhook setup SOURCE</code>, replacing SOURCE with
    the service name &mdash; for example, <code>github</code> or
    <code>stripe</code>.</p>""" % WEBHOOK_LEAD

# Guided sign-in (issues #207, #208, #313). Hidden entirely when the box
# passed no AGENT_BOX_CONNECT_BINS. data-busy tells the page whether a
# flow is mid-flight, the only thing that decides whether to poll at all;
# data-status + data-fp let it check {BASE}/status's tiny fingerprint
# before paying for a full page fetch - connectPoll used to re-fetch the
# whole page unconditionally every 2.5s while busy, regardless of whether
# anything had actually changed.
CONNECT_SECTION_TPL = """<section>
    <div class="sec-head">
      <h2 id="connections">Connections<a class="heading-anchor" href="#connections" aria-label="Copy link to Connections" title="Copy link to Connections"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    </div>
    <p class="note">Connect the accounts your assistants can use. Sign-in is
    handled securely by each provider, and this page does not display your
    credentials. API keys added manually below take priority.</p>
    <div id="connect-list" data-busy="{busy}" data-status="{status_url}"
         data-fp="{fp}">{cards}</div>
  </section>"""

# The user's landing page (HOME mode): a tabbed terminal workspace
# (issue #119) — one tab per session, the active one shown in an iframe
# onto that session's own path (/<user>/<session>/; same origin, so the
# auth cookie and its WebSocket upgrade work unchanged). Tabs are plain
# ?tab= links so the page works without JS (each click re-renders with
# the other terminal); SCRIPT upgrades that to
# client-side switching with background tabs kept attached. Session
# CRUD beyond "add" lives on the settings page.
#
# The add/delete banner is the FIRST element, above the tab bar (issue
# #188): it is page-level feedback, and sitting between the tabs and
# the panes it both prised the tab bar away from the terminal it labels
# and read as a message from the session in that pane.
#
# The (i) hint (issue #327): tmux's `mouse on` (issue #265) claims every
# button and drag for itself, not just the wheel — there is no tmux/xterm
# mouse-tracking mode that reports wheel events alone. So a plain
# click-drag now paints tmux's own copy-mode highlight instead of a
# browser selection, and it vanishes on mouse-up without reaching the
# clipboard (ttyd's bundled xterm.js has no OSC 52 support, so nothing
# server-side can bridge tmux's paste buffer to the browser clipboard
# either). xterm.js's own fallback is holding Shift (Option on a Mac)
# while dragging, which forces its native DOM selection — and that in
# turn is what ttyd auto-copies on selection change. On Mac that fallback
# also needed a ttyd flag (macOptionClickForcesSelection=true, next to
# the ttyd ExecStart below) since xterm.js ships it off by default; this
# hint is the other half — telling people the gesture exists at all.
# The gesture is spelled out TWICE in the span below, in `title` and in
# `aria-label`, and that is not a copy-paste slip: `title` is the pointer
# tooltip, while an `aria-label` REPLACES it as the accessible name and
# `title` is not read as a description once a name exists. A short name of
# its own ("Terminal mouse tip") would therefore be the whole of what a
# screen reader ever announced, so both attributes carry the instructions.
#
# Both trailing icons are inline SVG (ICON_INFO/ICON_GEAR below), not the
# text glyphs U+24D8/U+2699 they used to be. Two reasons, and the second
# is the one a desktop browser hides: U+2699 GEAR carries
# Emoji_Presentation, so iOS and Android substitute their COLOR emoji
# font for it — the settings control turned up as a shaded 3D gear next
# to a flat monochrome (i), visibly bigger and in the wrong palette,
# while the same page on a desktop looked merely a little uneven. Nothing
# in CSS fixes that: font-size only scales the emoji, and the glyph a
# font hands back is not ours to pick. Sized in px as SVG, the pair is
# the same 18px box everywhere and inherits currentColor like every
# other icon on the page.
#
# data-view on the <body> is the workspace's LAYOUT: `tabs`, one terminal
# filling the page, and `grid`, every session's terminal side by side at
# once (an operator running four agents wants to see all four working, not
# to click through them). It is one attribute and one set of panes for
# both, deliberately: a session's terminal is a live tmux client, and tmux
# sizes a window to its most recently used client, so a second attachment
# of the same session in a second layout would resize the session out from
# under the first. So the grid RE-LAYS the panes that are already there
# rather than mounting a set of its own, and no session is ever attached
# twice.
#
# The layout is a URL parameter (?view=grid), which is what makes it work
# with scripting off; SCRIPT intercepts the toggle so that flipping the
# layout does not navigate, since a navigation would tear down every
# attached terminal on the page.
HOME_BODY = """<body class="ws" data-view="{view}">
<div id="restart-banner">{restart_banner}</div><div id="msg-slot">{message}</div>
<nav class="tabs" id="tab-bar" aria-label="Sessions" data-term-base="{term_base}"
     data-sess-base="{action_base}">
  {tabs}
  <button type="button" class="btn add" data-toggle="session-editor"
          title="New session" aria-label="New session">+</button>
  <span class="spacer"></span>
  {view_toggle}
  <span class="hint" tabindex="0"
        aria-label="Terminal mouse tip. Mouse wheel scrolls the pane's history. Hold Shift (Option on a Mac) while clicking and dragging to select and copy text."
        title="Mouse wheel scrolls the pane's history. Hold Shift (Option on a Mac) while clicking and dragging to select and copy text.">{icon_info}</span>
  <a class="gear chat" href="{base}/chat/" title="Chat with this workspace (installable app)"
     aria-label="Chat app">{icon_chat}</a>
  <a class="gear" href="{base}/" title="Settings" aria-label="Settings">{icon_gear}</a>
</nav>
<div id="session-editor" class="editor">
  <form method="post" action="{action_base}/sessions/add">
    <input type="hidden" name="back" value="workspace">
    {new_session_fields}
  </form>
</div>
<div class="panes" id="panes">{panes}</div>
</body>
</html>
"""

BODY = """<main>
  <a class="repo" href="https://github.com/defangdevs/agent-box" title="agent-box on GitHub" aria-label="agent-box on GitHub">
    <svg viewBox="0 0 16 16" aria-hidden="true">
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38
      0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52
      -.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2
      -3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21
      2.2.82A7.65 7.65 0 0 1 8 3.86c.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82
      2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75
      -3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01
      8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/>
    </svg>
    GitHub
  </a>
  <a class="back" href="{term_home}">&larr; workspace</a>
  <h1><span class="mark">{mark}</span>Settings</h1>
  <div id="restart-banner">{restart_banner}</div><div id="msg-slot">{message}</div>
  <section aria-labelledby="resource-usage" data-resources-url="{base}/resources">
    <h2 id="resource-usage">Resource usage<a class="heading-anchor" href="#resource-usage" aria-label="Copy link to Resource usage" title="Copy link to Resource usage"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    <p class="note">Box CPU, memory and disk; hook session slots. Manual sessions bypass the limit. Refreshes every 5 seconds.</p>
    <dl class="resource-grid">
      <div><dt>CPU</dt><dd data-resource="cpu">Loading...</dd></div>
      <div><dt>Memory</dt><dd data-resource="memory">Loading...</dd></div>
      <div><dt>Disk</dt><dd data-resource="disk">Loading...</dd></div>
      <div><dt>Hook sessions</dt><dd data-resource="sessions">Loading...</dd></div>
    </dl>
    <noscript><p class="note">Enable JavaScript to view resource usage.</p></noscript>
  </section>
  {connect_section}
  {sessions_section}
  {profiles_section}
  {webhooks_section}
  {sites_section}
  <section>
    <div class="sec-head">
      <h2 id="api-keys-and-secrets">API keys and secrets<a class="heading-anchor" href="#api-keys-and-secrets" aria-label="Copy link to API keys and secrets" title="Copy link to API keys and secrets"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
      <button type="button" class="btn" data-toggle="secret-editor">Add secret</button>
    </div>
    <p class="note">Store API keys and other credentials used by your
    sessions. Values are hidden after you save them. Restart a session before
    expecting a change to take effect.</p>
    <div id="secret-editor" class="editor">
      <form id="secret-form" method="post" action="{base}/set">
        <div class="row">
          <input type="text" name="key" placeholder="KEY_NAME"
                 pattern="[A-Za-z_][A-Za-z0-9_]*" required
                 title="Letters, digits and underscores; must not start with a digit">
          <textarea name="value" class="secret-value" rows="2" spellcheck="false"
                    placeholder="value"
                    autocomplete="off" required></textarea>
          <button type="submit" class="btn" data-busy-label="Saving&hellip;">Save</button>
        </div>
        <p class="note">Saving a secret with the same name replaces its
        current value. Stored values cannot be viewed from this page.
        Multi-line values are supported.</p>
      </form>
    </div>
    <div id="secrets-list">{keys}</div>
  </section>
  {password_section}
  <section>
    <h2 id="maintenance">Maintenance<a class="heading-anchor" href="#maintenance" aria-label="Copy link to Maintenance" title="Copy link to Maintenance"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    <ul class="tbl danger">
      <li>
        <span class="dz"><strong>Restart all sessions</strong>
        <span class="note">Stops and restarts every running session. Any
        work that has not been saved will be lost. Sessions you stopped
        manually will remain stopped.
        <span id="restart-status" class="update-state" aria-live="polite"></span></span></span>
        <form method="post" action="{base}/restart" data-poll="restart"
              data-status="{base}/status"
              onsubmit="return confirm('Restart all sessions? Any work that has not been saved will be lost.');">
          <button type="submit" class="btn danger-btn">Restart all sessions</button>
        </form>
      </li>
      {domain_row}
      {update_row}
      {reboot_row}
    </ul>
  </section>
</main>
</html>
"""

# Drawn hidden for every user and filled in by the browser (settings.js
# refresh()), so rendering the page never reaches the agent: the first
# connection to its socket is what starts it, and a person with no keys
# should not start one by opening Settings.
SK_SECTION = """<section id="sk-section" data-sk-base="{base}/sk" hidden>
    <div class="sec-head">
      <h2 id="security-keys">Security keys</h2>
      <button type="button" class="btn" data-sk-enroll hidden>Add security key</button>
    </div>
    <p class="note">Sign in over SSH from this box with a hardware key,
    touched in this browser tab. No private key is stored here. Add each
    key's line below to the server's <code>authorized_keys</code>.</p>
    <ul class="tbl" id="sk-rows"></ul>
    <span class="note" id="sk-status" role="status" aria-live="polite"></span>
  </section>
"""


def render_sk_section():
    return SK_SECTION.replace("{base}", html.escape(BASE))


def passkey_date(ts):
    if not ts:
        return "never"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def render_passkey_section():
    """Passkeys for signing in to this box (issue #999). Rendered on the
    server; settings.js runs the WebAuthn ceremonies and reloads."""
    if not WEB_SESSION_DIR:
        return ""
    in_session = bool(getattr(_request_local, "session_cookie", False))
    rows = []
    creds = passkey_load()["credentials"]
    for cred in creds:
        rows.append(
            '<li><span class="dz"><strong>%s</strong><span class="note">%s &middot; '
            'added %s &middot; last used %s</span></span>'
            '<button type="button" class="btn danger-btn" data-passkey-remove="%s">'
            'Remove</button></li>' % (
                html.escape(cred["label"]), html.escape(cred["rp_id"]),
                passkey_date(cred.get("created")), passkey_date(cred.get("last_used")),
                html.escape(cred["id"], quote=True)))
    # The sign-in page answers 404 until a passkey exists, so only link it
    # then; the DNS-name guidance stays visible either way.
    if creds:
        # A passkey only works on the name it was enrolled on, so link that
        # name when this page is open on another one.
        here = passkey_rp_id(getattr(_request_local, "host", ""))
        names = [c["rp_id"] for c in creds]
        host = "" if here in names else passkey_signin_host(creds)
        link = html.escape(
            (("https://" + host) if host else "") + TERM_BASE + "/auth/passkey/",
            quote=True)
        signin = ' Sign in with a passkey at <a href="%s">%s</a>.' % (link, link)
    else:
        signin = ""
    signout = ('<button type="button" class="btn" data-passkey-signout>'
               'Sign out</button>')
    fresh = in_session and portal_session_fresh(
        getattr(_request_local, "session_value", ""))
    if in_session and not fresh:
        status = ('<p class="note">You are signed in with a passkey or a portal link. '
                  'Adding a passkey needs a sign-in from the last %d minutes: sign out, '
                  'then sign in again with the portal link or a passkey. %s</p>'
                  % (PASSKEY_ADD_FRESH // 60, signout))
        add = ""
    else:
        status = '<p class="note">%s</p>' % signout if in_session else ""
        add = '<button type="button" class="btn" data-passkey-add hidden>Add passkey</button>'
    return PASSKEY_SECTION.format(
        base=html.escape(BASE, quote=True), add=add, status=status,
        rows="".join(rows) or '<li><span class="note">No passkeys yet.</span></li>',
        signin=signin)


PASSKEY_SECTION = """<section id="passkey-section" data-passkey-base="{base}/passkeys">
    <div class="sec-head">
      <h2 id="passkeys">Passkeys</h2>
      {add}
    </div>
    <p class="note">Sign in to this box with Face ID, Touch ID, Windows Hello,
    a phone or a security key instead of the password. The password keeps
    working and is how you get back in if a device is lost.{signin} A passkey
    works only on the DNS name it was added from, not on an IP address, and
    not on another name the box answers to.</p>
    <p class="note" id="passkey-ip-hint" hidden>This page is open on an IP
    address, so a passkey cannot be added here. Point a name at this box under
    <a href="#custom-domain" data-domain-link>Maintenance &rarr; Custom
    domain</a>, then open the box at that name.</p>
    {status}
    <ul class="tbl" id="passkey-rows">{rows}</ul>
    <span class="note" id="passkey-status" role="status" aria-live="polite"></span>
  </section>
"""


PASSWORD_SECTION = """<section>
    <div class="sec-head">
      <h2 id="account">Account<a class="heading-anchor" href="#account" aria-label="Copy link to Account" title="Copy link to Account"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
      <button type="button" class="btn" data-toggle="password-editor">Change password</button>
    </div>
    <p class="note">Change the password used to open agent-box. You will be
    signed out on every device.</p>
    <div id="password-editor" class="editor">
      <form method="post" action="{base}/password" data-native>
        <div class="fields">
          <label class="field">Current password
            <input type="password" name="previous_password"
                   autocomplete="current-password" required>
          </label>
          <label class="field">New password
            <input type="password" name="new_password"
                   autocomplete="new-password" minlength="16" maxlength="64" required>
          </label>
          <label class="field">Confirm new password
            <input type="password" name="confirm_password"
                   autocomplete="new-password" minlength="16" maxlength="64" required>
          </label>
          <p class="note">Use 16&ndash;64 characters. Symbols generated
          by password managers are supported.</p>
          <div><button type="submit" class="btn">Update password</button></div>
        </div>
      </form>
    </div>
  </section>"""

UPDATE_ROW = """<li>
        <span class="dz"><strong>Update agent-box</strong>
        <span class="note">Updates agent-box and its AI tools, refreshes
        configuration, and restarts affected services. This usually takes a
        few minutes, and sessions may restart.{update_line}</span></span>
        <form method="post" action="{base}/update" data-poll="update"
              data-status="{base}/status"
              onsubmit="return confirm('Update agent-box now? Sessions may restart if needed.');">
          <button type="submit" class="btn danger-btn">Update agent-box</button>
        </form>
      </li>"""

# Last in Maintenance, because it is the widest: the machine, not a
# service. The note says what comes back by itself, so the choice is
# about the minute of downtime rather than about losing the box.
REBOOT_ROW = """<li>
        <span class="dz"><strong>Restart agent-box</strong>
        <span class="note">Makes agent-box unavailable for about a minute.
        Running sessions will stop, and any work that has not been saved will
        be lost. Use this when an update says a restart is required.{reboot_line}
        <span id="reboot-status" class="update-state" aria-live="polite"></span></span></span>
        <form method="post" action="{base}/reboot" data-poll="reboot"
              data-status="{base}/status"
              onsubmit="return confirm('Restart agent-box now? It will be unavailable for about a minute, and unsaved work will be lost.');">
          <button type="submit" class="btn danger-btn">Restart agent-box</button>
        </form>
      </li>"""

# Octicons (MIT) inlined so the page stays a single self-contained
# response.
ICON_INFO = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M0 8a8 8 0 1 1 16 0A8 8 0 0 1 0 8Zm8-6.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13Z'
    'M6.5 7.75A.75.75 0 0 1 7.25 7h1a.75.75 0 0 1 .75.75v2.75h.25a.75.75 0 0 1 0 1.5h-2a.75.75 '
    '0 0 1 0-1.5h.25v-2h-.25a.75.75 0 0 1-.75-.75ZM8 6a1 1 0 1 1 0-2 1 1 0 0 1 0 2Z"/></svg>'
)
ICON_GEAR = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 0a8.2 8.2 0 0 1 .701.031C9.444.095 9.99.645 10.16 1.29l.288 1.107c.018.066.079'
    '.158.212.224.231.114.454.243.668.386.123.082.233.09.299.071l1.103-.303c.644-.176 1.392.021 '
    '1.82.63.27.385.506.792.704 1.218.315.675.111 1.422-.364 1.891l-.814.806c-.049.048-.098.147'
    '-.088.294.016.257.016.515 0 .772-.01.147.038.246.088.294l.814.806c.475.469.679 1.216.364 '
    '1.891a7.977 7.977 0 0 1-.704 1.217c-.428.61-1.176.807-1.82.63l-1.102-.302c-.067-.019-.177'
    '-.011-.3.071a5.909 5.909 0 0 1-.668.386c-.133.066-.194.158-.211.224l-.29 1.106c-.168.646'
    '-.715 1.196-1.458 1.26a8.006 8.006 0 0 1-1.402 0c-.743-.064-1.289-.614-1.458-1.26l-.289'
    '-1.106c-.018-.066-.079-.158-.212-.224a5.738 5.738 0 0 1-.668-.386c-.123-.082-.233-.09-.299'
    '-.071l-1.103.303c-.644.176-1.392-.021-1.82-.63a8.12 8.12 0 0 1-.704-1.218c-.315-.675-.111'
    '-1.422.363-1.891l.815-.806c.05-.048.098-.147.088-.294a6.214 6.214 0 0 1 0-.772c.01-.147'
    '-.038-.246-.088-.294l-.815-.806C.635 6.045.431 5.298.746 4.623a7.92 7.92 0 0 1 .704-1.217'
    'c.428-.61 1.176-.807 1.82-.63l1.102.302c.067.019.177.011.3-.071.214-.143.437-.272.668-.386'
    '.133-.066.194-.158.211-.224l.29-1.106C6.009.645 6.556.095 7.299.03 7.53.01 7.764 0 8 0Z'
    'm-.571 1.525c-.036.003-.108.036-.137.146l-.289 1.105c-.147.561-.549.967-.998 1.189-.173.086'
    '-.34.183-.5.29-.417.278-.97.423-1.529.27l-1.103-.303c-.109-.03-.175.016-.195.045-.22.312'
    '-.412.644-.573.99-.014.031-.021.11.059.19l.815.806c.411.406.562.957.53 1.456a4.709 4.709 0 '
    '0 0 0 .582c.032.499-.119 1.05-.53 1.456l-.815.806c-.081.08-.073.159-.059.19.162.346.353.677'
    '.573.989.02.03.085.076.195.046l1.102-.303c.56-.153 1.113-.008 1.53.27.161.107.328.204.501'
    '.29.447.222.85.629.997 1.189l.289 1.105c.029.109.101.143.137.146a6.6 6.6 0 0 0 1.142 0c.036'
    '-.003.108-.036.137-.146l.289-1.105c.147-.561.549-.967.998-1.189.173-.086.34-.183.5-.29.417'
    '-.278.97-.423 1.529-.27l1.103.303c.109.029.175-.016.195-.045.22-.313.411-.644.573-.99.014'
    '-.031.021-.11-.059-.19l-.815-.806c-.411-.406-.562-.957-.53-1.456a4.709 4.709 0 0 0 0-.582c'
    '-.032-.499.119-1.05.53-1.456l.815-.806c.081-.08.073-.159.059-.19a6.464 6.464 0 0 0-.573'
    '-.989c-.02-.03-.085-.076-.195-.046l-1.102.303c-.56.153-1.113.008-1.53-.27a4.44 4.44 0 0 0'
    '-.501-.29c-.447-.222-.85-.629-.997-1.189l-.289-1.105c-.029-.11-.101-.143-.137-.146a6.6 6.6 '
    '0 0 0-1.142 0ZM11 8a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM9.5 8a1.5 1.5 0 1 0-3.001.001A1.5 1.5 0 0 '
    '0 9.5 8Z"/></svg>'
)
# The workspace's view switch and the grid tile's own "open this one full
# size" control. Octicons apps-16, square-16 and screen-full-16: four
# squares for the grid, one square for the single-pane view it toggles
# back to, and the outward arrows for a tile that wants the whole page.
ICON_GRID = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M1.5 3.25c0-.966.784-1.75 1.75-1.75h2.5c.966 0 1.75.784 1.75 1.75v2.5A1.75 1.75 0 '
    '0 1 5.75 7.5h-2.5A1.75 1.75 0 0 1 1.5 5.75Zm7 0c0-.966.784-1.75 1.75-1.75h2.5c.966 0 1.75'
    '.784 1.75 1.75v2.5a1.75 1.75 0 0 1-1.75 1.75h-2.5A1.75 1.75 0 0 1 8.5 5.75Zm-7 7c0-.966'
    '.784-1.75 1.75-1.75h2.5c.966 0 1.75.784 1.75 1.75v2.5a1.75 1.75 0 0 1-1.75 1.75h-2.5a1.75 '
    '1.75 0 0 1-1.75-1.75Zm7 0c0-.966.784-1.75 1.75-1.75h2.5c.966 0 1.75.784 1.75 1.75v2.5a1.75 '
    '1.75 0 0 1-1.75 1.75h-2.5a1.75 1.75 0 0 1-1.75-1.75ZM3.25 3a.25.25 0 0 0-.25.25v2.5c0 .138'
    '.112.25.25.25h2.5A.25.25 0 0 0 6 5.75v-2.5A.25.25 0 0 0 5.75 3Zm7 0a.25.25 0 0 0-.25.25v2.5'
    'c0 .138.112.25.25.25h2.5a.25.25 0 0 0 .25-.25v-2.5a.25.25 0 0 0-.25-.25Zm-7 7a.25.25 0 0 0'
    '-.25.25v2.5c0 .138.112.25.25.25h2.5a.25.25 0 0 0 .25-.25v-2.5a.25.25 0 0 0-.25-.25Zm7 0a.25'
    '.25 0 0 0-.25.25v2.5c0 .138.112.25.25.25h2.5a.25.25 0 0 0 .25-.25v-2.5a.25.25 0 0 0-.25'
    '-.25Z"/></svg>'
)
ICON_SINGLE = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M4 5.75C4 4.784 4.784 4 5.75 4h4.5c.966 0 1.75.784 1.75 1.75v4.5A1.75 1.75 0 0 1 '
    '10.25 12h-4.5A1.75 1.75 0 0 1 4 10.25Zm1.75-.25a.25.25 0 0 0-.25.25v4.5c0 .138.112.25.25'
    '.25h4.5a.25.25 0 0 0 .25-.25v-4.5a.25.25 0 0 0-.25-.25Z"/></svg>'
)
ICON_EXPAND = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M1.75 10a.75.75 0 0 1 .75.75v2.5c0 .138.112.25.25.25h2.5a.75.75 0 0 1 0 1.5h-2.5A'
    '1.75 1.75 0 0 1 1 13.25v-2.5a.75.75 0 0 1 .75-.75Zm12.5 0a.75.75 0 0 1 .75.75v2.5A1.75 1.75 '
    '0 0 1 13.25 15h-2.5a.75.75 0 0 1 0-1.5h2.5a.25.25 0 0 0 .25-.25v-2.5a.75.75 0 0 1 .75-.75Z'
    'M2.75 2.5a.25.25 0 0 0-.25.25v2.5a.75.75 0 0 1-1.5 0v-2.5C1 1.784 1.784 1 2.75 1h2.5a.75.75 '
    '0 0 1 0 1.5ZM10 1.75a.75.75 0 0 1 .75-.75h2.5c.966 0 1.75.784 1.75 1.75v2.5a.75.75 0 0 1'
    '-1.5 0v-2.5a.25.25 0 0 0-.25-.25h-2.5a.75.75 0 0 1-.75-.75Z"/></svg>'
)
ICON_LOCK = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M4 4a4 4 0 0 1 8 0v2h.25c.966 0 1.75.784 1.75 1.75v5.5A1.75 1.75 0 0 1 12.25 15'
    'h-8.5A1.75 1.75 0 0 1 2 13.25v-5.5C2 6.784 2.784 6 3.75 6H4Zm8.25 3.5h-8.5a.25.25 0 0 0'
    '-.25.25v5.5c0 .138.112.25.25.25h8.5a.25.25 0 0 0 .25-.25v-5.5a.25.25 0 0 0-.25-.25Z'
    'M10.5 6V4a2.5 2.5 0 1 0-5 0v2Z"/></svg>'
)
ICON_PENCIL = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M11.013 1.427a1.75 1.75 0 0 1 2.474 0l1.086 1.086a1.75 1.75 0 0 1 0 2.474l-8.61 '
    '8.61c-.21.21-.47.364-.756.445l-3.251.93a.75.75 0 0 1-.927-.928l.929-3.25c.081-.286.235'
    '-.547.445-.758l8.61-8.61Zm.176 4.823L9.75 4.81l-6.286 6.287a.253.253 0 0 0-.064.108l'
    '-.558 1.953 1.953-.558a.253.253 0 0 0 .108-.064Zm1.238-3.763a.25.25 0 0 0-.354 0L10.811 '
    '3.75l1.439 1.44 1.263-1.263a.25.25 0 0 0 0-.354Z"/></svg>'
)
ICON_DOWNLOAD = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M7.47 10.78a.75.75 0 0 0 1.06 0l3.75-3.75a.749.749 0 0 0-.326-1.275.749.749 0 0 0'
    '-.734.215L8.75 8.689V1.75a.75.75 0 0 0-1.5 0v6.939L4.78 5.97a.749.749 0 0 0-1.275.326.749'
    '.749 0 0 0 .215.734ZM3.75 13a.75.75 0 0 0 0 1.5h8.5a.75.75 0 0 0 0-1.5Z"/></svg>'
)
# What the secret row shows until someone asks for the value. Eight
# bullets, not the real length: even a length is a hint nobody needs on a
# page that may be on screen in a call.
SECRET_MASK = "&bull;" * 8

ICON_COPY = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 0-.25.25v7.5'
    'c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 0v1.5A1.75 1.75 0 0 1 '
    '9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z"/>'
    '<path d="M5 1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 '
    '14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25'
    'h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z"/></svg>'
)
ICON_CHECK = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L1.72 9.78a.751.751 '
    '0 0 1 .018-1.042.751.751 0 0 1 1.042-.018L6 11.94l6.72-6.72a.75.75 0 0 1 1.06 0Z"/></svg>'
)
ICON_STAR = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 .25a.75.75 0 0 1 .673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 '
    '2.97.719 4.192a.751.751 0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72'
    '-4.194L.818 6.374a.75.75 0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Zm0 2.445'
    'L6.615 5.5a.75.75 0 0 1-.564.41l-3.097.45 2.24 2.184a.75.75 0 0 1 .216.664l-.528 3.084 '
    '2.769-1.456a.75.75 0 0 1 .698 0l2.77 1.456-.53-3.084a.75.75 0 0 1 .216-.664l2.24-2.183'
    '-3.096-.45a.75.75 0 0 1-.564-.41L8 2.694Z"/></svg>'
)
ICON_STAR_FILL = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 .25a.75.75 0 0 1 .673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 '
    '2.97.719 4.192a.751.751 0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72'
    '-4.194L.818 6.374a.75.75 0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Z"/></svg>'
)
ICON_CHAT = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M1 2.75C1 1.784 1.784 1 2.75 1h10.5c.966 0 1.75.784 1.75 1.75v7.5A1.75 1.75 0 0 1 '
    '13.25 12H9.06l-2.573 2.573A1.458 1.458 0 0 1 4 13.543V12H2.75A1.75 1.75 0 0 1 1 10.25Zm1.75'
    '-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h2a.75.75 0 0 1 .75.75v2.19l2.72-2.72a.749.749 '
    '0 0 1 .53-.22h4.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z"/></svg>'
)
ICON_SEND = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M.989 8 .064 2.68a1.342 1.342 0 0 1 1.85-1.462l13.402 5.744a1.13 1.13 0 0 1 0 '
    '2.076L1.913 14.782a1.343 1.343 0 0 1-1.85-1.463L.99 8Zm.603-5.288L2.38 7.25h4.87a.75.75 '
    '0 0 1 0 1.5H2.38l-.788 4.538L13.929 8Z"/></svg>'
)
ICON_CLIP = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M12.212 3.02a1.753 1.753 0 0 0-2.478.003l-5.83 5.83a3.007 3.007 0 0 0-.88 2.127c0 '
    '.8.317 1.57.88 2.131.56.563 1.322.88 2.126.88.796 0 1.564-.317 2.127-.88l5.83-5.83a.75.75 0 0 1 '
    '1.061 1.06l-5.83 5.83a4.5 4.5 0 0 1-6.364-6.364l5.83-5.83a3.25 3.25 0 0 1 4.6 4.6L7.67 11.35a2 '
    '2 0 1 1-2.828-2.83l5.83-5.829a.75.75 0 0 1 1.06 1.061L5.9 9.58a.5.5 0 1 0 .707.707l5.605-5.606'
    'a1.751 1.751 0 0 0 0-2.478Z" transform="translate(0 1)"/></svg>'
)
ICON_MIC = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 1a2.5 2.5 0 0 0-2.5 2.5v4a2.5 2.5 0 0 0 5 0v-4A2.5 2.5 0 0 0 8 1Zm-4 6.5a.75.75 0 '
    '0 0-1.5 0 5.5 5.5 0 0 0 4.75 5.45V14.5h-1.5a.75.75 0 0 0 0 1.5h4.5a.75.75 0 0 0 0-1.5h-1.5v-1.55'
    'A5.5 5.5 0 0 0 13.5 7.5a.75.75 0 0 0-1.5 0 4 4 0 0 1-8 0Z" transform="translate(0 -.5)"/></svg>'
)
ICON_BELL = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 16a2 2 0 0 0 1.985-1.75c.017-.137-.097-.25-.235-.25h-3.5c-.138 0-.252.113-.235.25A2 2 0 0 0 8 16ZM3 5a5 5 0 0 1 10 0v2.947c0 .05.015.098.042.139l1.703 2.555A1.519 1.519 0 0 1 13.482 13H2.518a1.516 1.516 0 0 1-1.263-2.36l1.703-2.554A.255.255 0 0 0 3 7.947Zm5-3.5A3.5 3.5 0 0 0 4.5 5v2.947c0 .346-.102.683-.294.97l-1.703 2.556a.017.017 0 0 0-.003.01l.001.006c0 .002.002.004.004.006l.006.004.007.001h10.964l.007-.001.006-.004.004-.006.001-.007a.017.017 0 0 0-.003-.01l-1.703-2.554a1.745 1.745 0 0 1-.294-.97V5A3.5 3.5 0 0 0 8 1.5Z"/></svg>'
)
ICON_TERM = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M0 2.75C0 1.784.784 1 1.75 1h12.5c.966 0 1.75.784 1.75 1.75v10.5A1.75 1.75 0 0 1 14.25 15H1.75A1.75 1.75 0 0 1 0 13.25Zm1.75-.25a.25.25 0 0 0-.25.25v10.5c0 .138.112.25.25.25h12.5a.25.25 0 0 0 .25-.25V2.75a.25.25 0 0 0-.25-.25ZM7.25 8a.75.75 0 0 1-.22.53l-2.25 2.25a.749.749 0 0 1-1.275-.326.749.749 0 0 1 .215-.734L5.44 8 3.72 6.28a.749.749 0 0 1 .326-1.275.749.749 0 0 1 .734.215l2.25 2.25c.141.14.22.331.22.53Zm1.5 1.5h3a.75.75 0 0 1 0 1.5h-3a.75.75 0 0 1 0-1.5Z"/></svg>'
)
ICON_X = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M3.72 3.72a.75.75 0 0 1 1.06 0L8 6.94l3.22-3.22a.749.749 0 0 1 1.275.326.749.749 '
    '0 0 1-.215.734L9.06 8l3.22 3.22a.749.749 0 0 1-.326 1.275.749.749 0 0 1-.734-.215L8 9.06'
    'l-3.22 3.22a.751.751 0 0 1-1.042-.018.751.751 0 0 1-.018-1.042L6.94 8 3.72 4.78a.75.75 0 '
    '0 1 0-1.06Z"/></svg>'
)
ICON_TRASH = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M11 1.75V3h2.25a.75.75 0 0 1 0 1.5H2.75a.75.75 0 0 1 0-1.5H5V1.75C5 .784 5.784 '
    '0 6.75 0h2.5C10.216 0 11 .784 11 1.75ZM4.496 6.675l.66 6.6a.25.25 0 0 0 .249.225h5.19'
    'a.25.25 0 0 0 .249-.225l.66-6.6a.75.75 0 0 1 1.492.149l-.66 6.6A1.748 1.748 0 0 1 '
    '10.595 15h-5.19a1.75 1.75 0 0 1-1.741-1.575l-.66-6.6a.75.75 0 1 1 1.492-.15ZM6.5 1.75'
    'V3h3V1.75a.25.25 0 0 0-.25-.25h-2.5a.25.25 0 0 0-.25.25Z"/></svg>'
)

# Progressive enhancement: submit forms via fetch and patch the three
# swap regions (message, secrets list, sessions list) in place, so
# changes show up without a page reload; poll briefly while a session
# is still "starting" so the state flips to "live" on its own. The
# inline confirm() guards run before the submit event reaches us — a
# dismissed dialog cancels the event, so we only see accepted ones.
# Idiomorph (0BSD) morphs the live DOM toward re-rendered HTML instead of
# replacing it, which is what lets a swap keep focus, caret and scroll. It is
# vendored rather than fetched: the pages load no external asset, and a
# deployed box fetches this module as a single file (issue #51), so there is
# no second request to make. modules/src/vendor/vendor.json is its pin —
# `python3 scripts/check_vendor.py` verifies it and reports upstream releases.
# Its own <script> element, not a concatenation: a minified bundle that
# happens to end without a semicolon would otherwise let ASI glue it onto the
# IIFE that opens settings.js, turning the pair into a call. Two elements are
# parsed independently, so an upstream bump cannot introduce that. The `var`
# still lands on window, which is how settings.js reaches it.
SCRIPT = """<script>
@@include:vendor/idiomorph.min.js@@
</script>
<script>
@@include:vendor/qrcode.js@@
</script>
<script>
@@include:settings.js@@
</script>
"""


def render_keys(keys):
    base = html.escape(BASE)
    rows = []
    for key in keys:
        safe = html.escape(key)
        rows.append(
            f'<li><span class="nm">{ICON_LOCK}<code>{safe}</code></span>'
            f'<span class="acts">'
            f'<button type="button" class="icon" data-edit="{safe}" '
            f'aria-label="Edit" title="Update {safe}">{ICON_PENCIL}</button>'
            f'<form class="inline" method="post" action="{base}/delete" '
            f'onsubmit="return confirm(\'Delete {safe}?\');">'
            f'<input type="hidden" name="key" value="{safe}">'
            f'<button type="submit" class="icon idanger" aria-label="Delete" '
            f'title="Delete {safe}">{ICON_TRASH}</button></form>'
            f'</span></li>'
        )
    body = "".join(rows) if rows else '<li class="empty">No secrets yet.</li>'
    return '<ul class="tbl"><li class="tbl-head">Name</li>' + body + "</ul>"


# The value the profile picker posts for a bare shell session. A profile
# NAME can only hold [A-Za-z0-9_-], so a leading ":" cannot collide with a
# real profile - including one somebody names "shell", which is legal (what
# #493 refuses is HARNESS=shell, not the name).
SHELL_PSEUDO_PROFILE = ":shell"

# The value the profile picker posts to start codex's remote-control pairing
# daemon instead of a profile's interactive TUI (issue #623). Same shape as
# SHELL_PSEUDO_PROFILE and for the same reason: a profile NAME can only hold
# [A-Za-z0-9_-] (PROFILE_NAME_RE), so a leading ":" cannot collide with one.
# The daemon is a different PROGRAM entirely (supervisor.sh's codex+rc
# branch), not a codex profile with a flag flipped -- it has no model,
# effort or profile of its own, since the paired client decides those -- so
# it gets its own pseudo-profile rather than overloading a real one.
CODEX_DAEMON_PSEUDO_PROFILE = ":codex-daemon"
CODEX_RC_PSEUDO_PROFILE = ":codex-remote-control"  # compatibility

# Claude's persistent server is also not a worker profile. Keep it distinct
# from the older `--remote-control` TUI behavior so existing sessions do not
# change programs when this feature lands (issue #383).
CLAUDE_DAEMON_PSEUDO_PROFILE = ":claude-daemon"
CLAUDE_RC_PSEUDO_PROFILE = ":claude-remote-control"  # compatibility


def render_profile_options(profiles):
    """The session row's profile <select> - now the ONLY control on it
    (issue #493).

    It used to sit beside an assistant <select> and override it. That pair
    could not express what a box actually is any more: a box installs its
    assistants on demand, so there is no default one for the other select to
    preselect, and two controls that both name an assistant made "which of
    these two did I just change" a question the page could not answer.

    So the profile is the whole answer, and every entry here starts a
    session on its own terms. `shell` is offered as a pseudo-profile rather
    than a profile file: it is a session KIND with no model, reasoning level
    or instructions to save, which is the same reason agent-box-profile
    refuses it as a HARNESS.

    Nothing is preselected unless the user marked a DEFAULT profile
    (issue #753). The box has no default assistant of its own, so without
    that choice the page asks rather than guessing - the rule the profile
    editor's own picker already follows.

    Without a resolver there is no picker at all. The settings unit is
    socket activated with stopIfChanged = false, so a daemon that survived
    an update can still be running on the environment it started with - and
    on one that predates AGENT_BOX_PROFILE_BIN every pick would fail. Such a
    daemon can still start the standalone Remote Control servers or a shell,
    none of which needs a resolver, and says why the profiles are missing.
    """
    shell_opt = ('<option value="%s">shell (no assistant)</option>'
                 % SHELL_PSEUDO_PROFILE)
    standalone = []
    if "codex" in AGENTS:
        standalone.append('<option value="%s">codex daemon (Remote Control, no profile)</option>' % CODEX_DAEMON_PSEUDO_PROFILE)
    if "claude" in AGENTS:
        standalone.append('<option value="%s">claude daemon (Remote Control, no profile)</option>' % CLAUDE_DAEMON_PSEUDO_PROFILE)
    standalone.append(shell_opt)
    if not PROFILE_BIN:
        return ('<option value="" disabled selected>Restart the settings '
                'service to list profiles</option>' + "".join(standalone))
    default = default_profile(profiles)
    items = ['<option value="" disabled%s>Choose a profile</option>'
             % ("" if default else " selected")]
    for name in sorted(profiles):
        safe = html.escape(name)
        harness = html.escape(profiles[name]["reserved"].get("HARNESS") or "")
        label = f"{safe} ({harness})" if harness else safe
        if name == default:
            label += ", default"
        sel = " selected" if name == default else ""
        items.append(f'<option value="{safe}"{sel}>{label}</option>')
    # Real profiles open interactive workers; the standalone servers and
    # shell are their own entries, independent of the profile resolver.
    items.extend(standalone)
    return "".join(items)


# The harnesses a PROFILE may name: the installed ones, minus "shell"
# (issue #493). A profile is a worker - a harness plus the model, effort and
# prompt that tell two workers on it apart - and "shell" has none of those,
# so a profile built around it configures nothing. It stays in AGENTS,
# because a shell SESSION is still a session kind; only the profile editor
# refuses it. agent-box-profile applies the same rule, so the page cannot
# offer a value the CLI would reject.
PROFILE_AGENTS = [a for a in AGENTS if a != "shell"]


def render_harness_options(selected=""):
    """The profile editor's assistant <select>.

    It has a blank entry, but that entry is a PROMPT and not a value: a
    profile must name its assistant (issue #493). There used to be a
    "default assistant" option here, resolving through the box-wide default
    agent the same way a session with no --harness does. A box now starts with
    no assistant installed and installs them on demand, so "the default one"
    names nothing anybody chose - and a profile that resolved through it
    would quietly become a different worker the day the box's configuration
    changed. So the blank entry is unselectable: the form asks, and the
    resolver refuses a profile that never answered.
    """
    blank_sel = "" if selected else " selected"
    items = ['<option value="" disabled%s>Choose an assistant</option>'
             % blank_sel]
    for agent in PROFILE_AGENTS:
        safe = html.escape(agent)
        sel = " selected" if agent == selected else ""
        items.append(f'<option value="{safe}"{sel}>{safe}</option>')
    return "".join(items)


# The reasoning-level values a profile's EFFORT may hold (issue #493's
# layout checklist: a picker, not free text). These are the labels claude's
# own --effort accepts; agent-box-profile passes the same string straight
# through to codex as `-c model_reasoning_effort=VALUE`, so one list serves
# both today's harnesses without the picker needing to know which one a
# profile names. A harness that cannot use EFFORT at all (there is none
# yet) would simply never be asked, exactly as a blank free-text field
# never was.
PROFILE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def render_effort_options(selected=""):
    """The profile editor's reasoning-level <select>. Blank is a real,
    selectable value ("default") rather than a prompt: it means "start this
    profile's harness with no --effort of its own", the same thing an empty
    free-text field used to mean. A SELECTED value outside the known list
    (set by an older free-text field, or by `agent-box-profile` directly) is
    kept as its own option rather than silently dropped - the alternative is
    a select that shows "default" while the stored profile still carries the
    old value, so hitting Save with nothing touched would erase it.
    """
    blank_sel = "" if selected else " selected"
    items = ['<option value=""%s>default</option>' % blank_sel]
    known = selected in PROFILE_EFFORT_LEVELS
    if selected and not known:
        safe = html.escape(selected)
        items.append(f'<option value="{safe}" selected>{safe}</option>')
    for level in PROFILE_EFFORT_LEVELS:
        sel = " selected" if level == selected else ""
        items.append(f'<option value="{level}"{sel}>{level}</option>')
    return "".join(items)


# The MODEL field is a picker, but an OPEN one (issue #493's layout
# checklist: "if possible, make model input a picker too - but model IDs
# change often so not sure if we can dynamically inspect?").
#
# Both halves of that worry are right, and they pull opposite ways, so the
# control is an <input list> over a <datalist> rather than a <select>: a
# model this box has never heard of stays typeable, and a profile already
# naming one survives a Save with nothing touched - the same rule
# render_effort_options() keeps for a value its own list does not know.
# A closed picker would break both.
#
# What CAN be inspected is the alias. Aliases are the stable half of the
# churn: `opus` and `sonnet` outlive the dated IDs behind them, which is
# exactly why the harnesses publish them. So the list is read off the
# harness itself and never written down here - a box learns a new alias the
# day its harness updates, and there is no table for us to let rot.
#
# The `--model` option's own description block, and nothing else in the
# help: other options quote values too (claude's --fallback-model, codex's
# --sandbox), and harvesting those would offer a sandbox mode as a model.
_MODEL_OPT_RE = re.compile(r"^[ \t]*(?:-[A-Za-z],[ \t]+)?--model[ \t=<\[]", re.M)
# Where that block ends: the next option's own line. A description line
# that happens to start with a dash truncates the block early, which costs
# a suggestion and never invents one.
_NEXT_OPT_RE = re.compile(r"^[ \t]{0,10}-{1,2}[A-Za-z]", re.M)
# The one case with no such line after it is a `--model` that ends the help,
# where the block would run to the end of the page and quote whatever prose
# follows. A ceiling rather than a cleverer boundary: this is a suggestion
# list, and a dozen is already more than a picker wants to show.
_MODEL_HINT_MAX = 12
# A quoted name inside it. The charset is what stops `model's full name`
# from pairing that apostrophe with the next quote: the run between them
# holds spaces, so no match is possible there and the scan resumes at the
# real opening quote of the example that follows.
_MODEL_NAME_RE = re.compile(r"'([A-Za-z0-9][A-Za-z0-9._-]{1,63})'")
# The same charset, for a name that arrives bare (codex's catalog) rather
# than quoted in prose.
_MODEL_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}")
# harness_model_aliases()' answers, keyed on (binary, stamp) and holding
# (names, retry_at). retry_at is None for a real answer - it stands until
# the binary itself changes - and a monotonic deadline for a probe that
# could not be made, which is a thing to try again rather than a fact
# about the harness.
_MODEL_ALIAS_RETRY = 60.0
_model_alias_cache = {}


def binary_stamp(path):
    """(mtime, size) for a binary, or None when it is not there. Used only
    as a cache KEY, so an upgraded harness is re-read rather than answered
    from the list the old one published."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def probe_codex_catalog(binary):
    """codex's own model catalog as a tuple of names.

    () is an ANSWER: this codex ran and has no `debug models` (a non-zero
    exit), which will not change until the binary does. None is a
    NON-answer - a timeout, a spawn failure or output that is not the
    catalog - which probe_model_aliases() must not let the help fallback
    turn into a cached empty list.

    codex's `--help` names no model, but `codex debug models` prints the
    catalog its own /model picker reads (codex-cli 0.165 has it; an older
    one does not, and answers with an error). That is the same "read it off
    the harness" rule as the help scrape, from a better page: the slugs the
    harness itself LISTS to its users (visibility "list"), in its own
    priority order, so a hidden internal entry is never offered.

    Only ever run for codex. The subcommand is codex's; handed to another
    CLI, `debug models` could just as well be read as a prompt.
    """
    try:
        proc = subprocess.run(
            [binary, "debug", "models"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write("profiles: codex model catalog: %s\n" % exc)
        return None
    if proc.returncode != 0:
        return ()
    try:
        models = json.loads(proc.stdout).get("models")
    except (ValueError, AttributeError):
        return None
    if not isinstance(models, list):
        return None
    listed = [m for m in models if isinstance(m, dict)
              and m.get("visibility") == "list"
              and isinstance(m.get("slug"), str)
              and _MODEL_SLUG_RE.fullmatch(m["slug"])]
    listed.sort(key=lambda m: m.get("priority")
                if isinstance(m.get("priority"), int) else 1 << 30)
    names = []
    for model in listed:
        if model["slug"] not in names:
            names.append(model["slug"])
        if len(names) >= _MODEL_HINT_MAX:
            break
    return tuple(names)


def probe_model_aliases(binary, harness=None):
    """Ask one harness what models it names, or None when it could not be
    asked at all.

    codex first asks its catalog (probe_codex_catalog) and falls back to
    its help page only when that cannot answer.

    The two answers are deliberately different things. () is an ANSWER -
    the CLI ran and its `--model` puts no name forward, which is an old
    codex without a catalog. None is a non-answer: the probe timed out, or
    raced a lazy `nix profile add` still linking the binary, or the CLI printed nothing
    whatsoever, and asking again later may well succeed. Only the caller
    can act on that difference, and it does - see the cache above.
    """
    catalog = None
    if harness == "codex":
        catalog = probe_codex_catalog(binary)
        if catalog:
            return catalog
    try:
        proc = subprocess.run(
            [binary, "--help"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write("profiles: model hints: %s\n" % exc)
        return None
    # stdout first, but not exclusively: a CLI that prints its usage on
    # stderr is not a CLI that has no aliases. Nothing on EITHER is not a
    # help page - it is a CLI that could not answer.
    text = proc.stdout or proc.stderr or ""
    if not text.strip():
        return None
    opt = _MODEL_OPT_RE.search(text)
    if not opt:
        if harness == "codex" and catalog is None:
            # Same rule as below: without a catalog this help is not the
            # CLI's final word, so keep the empty retryable.
            return None
        return ()
    rest = text[opt.end():]
    end = _NEXT_OPT_RE.search(rest)
    block = rest[:end.start()] if end else rest
    names = []
    for name in _MODEL_NAME_RE.findall(block):
        if name not in names:
            names.append(name)
        if len(names) >= _MODEL_HINT_MAX:
            break
    if harness == "codex" and catalog is None and not names:
        # The catalog could not be asked and the help names nothing, which
        # is what codex's help always says: that empty is the help's
        # answer, not the catalog's, so keep it retryable.
        return None
    return tuple(names)


def harness_model_aliases(binary, stamp, harness=None):
    """The model names a harness's own `--help` puts forward, as a tuple.

    claude names them ("an alias for the latest model (e.g. 'fable',
    'opus', or 'sonnet') or a model's full name (e.g. 'claude-fable-5')").
    codex's help documents none - its `--model` says only "Model the agent
    should use" - so codex is asked for its catalog instead (see
    probe_codex_catalog). A codex too old to have one contributes nothing
    here rather than us guessing a list on its behalf and shipping it
    stale.

    Empty either way to the caller: the field is free text, so a probe
    that cannot run costs a suggestion and never a save. What the two
    cases do NOT share is how long that emptiness lasts. `stamp` is
    binary_stamp(), so a real answer is keyed to the binary that gave it
    and an upgrade re-reads - but a FAILURE under that same key would
    outlive its cause, and an unchanged binary's stamp never moves. A box
    whose probe timed out once under load would then offer nothing for
    that harness until the daemon restarted, with `claude --help` working
    perfectly on the very next call. So a failure is held only long enough
    not to re-fork on every render of a per-second live feed.
    """
    if not binary:
        return ()
    key = (binary, stamp, harness)
    hit = _model_alias_cache.get(key)
    if hit is not None and (hit[1] is None or time.monotonic() < hit[1]):
        return hit[0]
    names = probe_model_aliases(binary, harness)
    if len(_model_alias_cache) > 16:
        # Same reasoning as _transcript_cache: the keyspace grows with
        # every binary ever probed, and there is nothing here worth an
        # eviction policy.
        _model_alias_cache.clear()
    _model_alias_cache[key] = (
        ((), time.monotonic() + _MODEL_ALIAS_RETRY) if names is None
        else (names, None))
    return names or ()


def model_hints(harness, profiles):
    """What to OFFER as a model for this harness, most useful first.

    Two sources, and neither can go stale on its own. The harness's own
    aliases come first because they are what a new profile most often
    wants. Then every MODEL already saved in a profile that names this
    harness: free, exactly the set this box actually uses, and the only
    source a harness with a silent `--help` has at all.

    The binary comes from the connections list (CONNECT_BINS, via
    connect_flow) - which is where the owner's call on #493 put the harness
    list too - so a harness the box has not installed yet is probed no more
    than its card is: connect_flows() already dropped it to bin=None.
    """
    flow = connect_flow(harness)
    binary = flow["bin"] if flow else None
    hints = []
    if binary:
        for name in harness_model_aliases(binary, binary_stamp(binary),
                                          harness):
            if name not in hints:
                hints.append(name)
    for name in sorted(profiles):
        res = profiles[name]["reserved"]
        model = res.get("MODEL")
        if model and (res.get("HARNESS") or "") == harness and model not in hints:
            hints.append(model)
    return tuple(hints)


# The id the client reads the suggestions out of. It rides inside
# #profiles-list so a save that adds a model refreshes it with the rows.
MODEL_HINTS_ID = "model-hints"


def render_model_hints(profiles):
    """Every harness's suggestions as one JSON blob the client reads.

    NOT a <datalist>. The browser draws that popup itself, and these pages
    hand it no palette it will honour - the suggestions arrived as
    near-black text on a dark ground on a real browser, and no CSS of ours
    reaches inside it. The working-directory field (issue #131) already
    solved this by owning its popup outright: one <ul class="ac"> the page
    styles like everything else. This is the same control with a different
    source, so it inherits that answer instead of re-litigating it.

    A <script type="application/json"> rather than an attribute per row:
    the entries belong to the HARNESS, not to the row, and the row's
    assistant is a picker the operator can change without saving. The
    client reads the list when it opens the popup, so there is no
    attribute to keep in step with a control beside it.
    """
    hints = {}
    for harness in PROFILE_AGENTS:
        found = model_hints(harness, profiles)
        if found:
            hints[harness] = list(found)
    if not hints:
        return ""
    # Inside a <script>, the HTML parser looks for "</script" and nothing
    # else, so escaping "<" is the whole of what this needs - html.escape()
    # would be wrong here, since the client parses the text as JSON and
    # would get "&quot;" where it wants a quote. A MODEL is operator text
    # (an alias is charset-constrained, a saved profile's value is not).
    blob = json.dumps(hints, sort_keys=True).replace("<", "\\u003c")
    return ('<script type="application/json" id="%s">%s</script>'
            % (MODEL_HINTS_ID, blob))


def render_profiles(profiles, usage=None, secrets=None, usage_unknown=False):
    """The profiles list. Each row folds open onto its launch config and its
    environment KEY NAMES — never a value, the rule `agent-box-profile show`
    and `env ls` already keep, and the one that matters most here because a
    profile is exactly where a token ends up.

    `usage` is profile_usage(watches) (#582): a profile a standing watch
    resolves to right now says so on its own row, not only on the watch's,
    because the delete button lives here and the cost of pressing it by
    mistake is a watch quietly starting the box default agent instead - no
    error, no dropped events, just a worker nobody chose. Defaults to none
    in use, for a caller (a unit test, mainly) that has no watch list to
    hand and does not care.

    `secrets` is read_profile_secrets(): {profile: [{name, configured}]}.
    A profile folds open onto TWO lists that must not be confused - harness
    environment (the assistant starts with it) and secrets for tools (the
    assistant never sees them). None, or a profile missing from it, means
    the broker is off or did not answer, and that half is not drawn.

    `usage_unknown` is True when the watch probe failed: no profile is then
    claimed unused, and the delete confirmation says the check failed."""
    usage = usage or {}
    secrets = secrets or {}
    base = html.escape(BASE)
    default = default_profile(profiles)
    rows = []
    for name in sorted(profiles):
        safe = html.escape(name)
        res = profiles[name]["reserved"]
        is_default = name == default
        # The summary line answers "what worker is this" without a click:
        # the harness, then whatever narrows it.
        bits = ["default"] if is_default else []
        for key in ("HARNESS", "MODEL", "EFFORT"):
            if res.get(key):
                bits.append(html.escape(res[key]))
        if res.get("SYSTEM_PROMPT"):
            bits.append("instructions")
        env_keys = profiles[name]["env"]
        if env_keys:
            bits.append("%d harness setting%s" % (
                len(env_keys), "" if len(env_keys) == 1 else "s"))
        secret_items = secrets.get(name)
        configured = [i for i in secret_items or [] if i["configured"]]
        if configured:
            bits.append("%d secret%s" % (
                len(configured), "" if len(configured) == 1 else "s"))
        topics = usage.get(name) or []
        watch_warn = ""
        if usage_unknown:
            bits.append("standing-watch use unavailable")
            watch_warn = (
                " Standing-watch usage could not be checked, so a watch "
                "may still use it; if one does, it would start the box "
                "default agent instead."
            )
        elif topics:
            plural = "" if len(topics) == 1 else "es"
            bits.append("used by %d standing watch%s" % (len(topics), plural))
            # RAW here, not html.escape()'d: this only ever reaches the
            # confirm() dialog below, built through json.dumps() rather than
            # hand-spliced into a quoted JS string. A webhook topic is a
            # source:key the operator (or a hand edit of the dispatch file)
            # chooses, and local-webhook's own key charset allows an
            # apostrophe - html.escape() alone would leave `&#x27;` in the
            # HTML attribute, which the BROWSER decodes back to `'` before
            # handing the onsubmit text to the JS parser, breaking out of a
            # hand-quoted confirm('...') string.
            topic_list = ", ".join(topics)
            watch_warn = (
                " It is used by %d standing watch%s: %s. After deleting, "
                "%s the box default agent instead."
                % (len(topics), plural, topic_list,
                   "that watch starts" if len(topics) == 1
                   else "those watches start")
            )
        # Each bit was escaped as it went in, so the join must NOT be
        # escaped again: a MODEL holding "&" or "<" would render as visible
        # entity text ("&amp;lt;").
        meta = " · ".join(bits) if bits else "empty"
        # Environment keys, by name. Each gets its own delete button rather
        # than a form field to blank: dropping a key and setting it to the
        # empty string are different states in the store, and only one of
        # them is what "remove this" means.
        chips = []
        for key in env_keys:
            k = html.escape(key)
            chips.append(
                f'<li><span class="nm">{ICON_LOCK}<code>{k}</code></span>'
                f'<span class="acts">'
                f'<button type="button" class="icon" data-kv-edit="env" '
                f'data-kv-profile="{safe}" data-kv-key="{k}" aria-label="Edit" '
                f'title="Replace the value of {k}">{ICON_PENCIL}</button>'
                f'<form class="inline" method="post" '
                f'action="{base}/profiles/delkey" '
                f'onsubmit="return confirm(\'Remove {k} from profile {safe}?\');">'
                f'<input type="hidden" name="name" value="{safe}">'
                f'<input type="hidden" name="key" value="{k}">'
                f'<button type="submit" class="icon idanger" aria-label="Remove" '
                f'title="Remove {k} from {safe}">{ICON_TRASH}</button></form>'
                f'</span></li>'
            )
        env_list = ('<ul class="tbl subs">' + "".join(chips) + "</ul>") if chips else (
            '<p class="note">No harness settings.</p>')
        secret_half = ""
        if secret_items is not None:
            rows_s = []
            for item in secret_items:
                n = html.escape(item["name"])
                if item["configured"]:
                    rows_s.append(
                        f'<li><span class="nm">{ICON_LOCK}<code>{n}</code></span>'
                        f'<span class="acts">'
                        f'<button type="button" class="icon" data-kv-edit="secret" '
                        f'data-kv-profile="{safe}" data-kv-key="{n}" aria-label="Edit" '
                        f'title="Replace the value of {n}">{ICON_PENCIL}</button>'
                        f'<form class="inline" method="post" '
                        f'action="{base}/profiles/delsecret" '
                        f'onsubmit="return confirm(\'Remove secret {n} from profile {safe}?\');">'
                        f'<input type="hidden" name="name" value="{safe}">'
                        f'<input type="hidden" name="key" value="{n}">'
                        f'<button type="submit" class="icon idanger" aria-label="Remove" '
                        f'title="Remove secret {n} from {safe}">{ICON_TRASH}</button>'
                        f'</form></span></li>')
                else:
                    rows_s.append(
                        f'<li><span class="nm">{ICON_LOCK}<code>{n}</code></span>'
                        f'<span class="meta">removed; the name stays reserved</span></li>')
            secret_list = ('<ul class="tbl subs">' + "".join(rows_s) + "</ul>") if rows_s else (
                '<p class="note">No secrets.</p>')
            secret_half = (
                f'<div class="kv-head"><p class="sub-head">Secrets for tools</p>'
                f'<button type="button" class="btn" data-kv-add="secret" '
                f'data-kv-profile="{safe}">Add</button></div>'
                f'<p class="note">Values the assistant never sees. It can only '
                f'ask a tool (<code>exec_with_secrets</code>) to run one command '
                f'with chosen secrets. Values are hidden after you save them. '
                f'A name can be a secret or a harness setting, not both.</p>'
                f'{secret_list}')
        # Pre-filled edit form: the launch fields come back as they are
        # stored, so an edit is an edit and not a retype. SYSTEM_PROMPT is a
        # textarea for the same reason it is one above — it can span lines.
        prompt_val = html.escape(res.get("SYSTEM_PROMPT") or "")
        # json.dumps(), not hand-quoted JS: `name` is charset-restricted
        # (PROFILE_NAME_RE), but watch_warn's topic names are not, so this is
        # where the confirm() dialog's whole message gets ONE correct
        # escaping instead of a second, wrong one — html.escape() on its own
        # protects the HTML attribute but leaves the JS string quoting to
        # hope, and a topic holding an apostrophe broke out of it.
        confirm_js = html.escape(
            json.dumps(
                "Delete profile %s?%s%s Sessions already running keep what "
                "they started with." % (
                    name, watch_warn,
                    " It is the default profile: new sessions will ask "
                    "which profile to start." if is_default else "")
            ),
            quote=True,
        )
        # A star toggles the default (issue #753): filled on the default,
        # outline on the rest. One button, the same form either way - `on`
        # says which direction it goes.
        if is_default:
            star = (f'<input type="hidden" name="on" value="0">'
                    f'<button type="submit" class="icon idefault on" '
                    f'aria-label="Default profile" aria-pressed="true" '
                    f'title="{safe} is the default profile - click to unset">'
                    f'{ICON_STAR_FILL}</button>')
        else:
            star = (f'<input type="hidden" name="on" value="1">'
                    f'<button type="submit" class="icon idefault" '
                    f'aria-label="Make default" aria-pressed="false" '
                    f'title="Make {safe} the default profile for new sessions">'
                    f'{ICON_STAR}</button>')
        rows.append(
            f'<li class="foldrow prof-row"><details><summary>'
            f'<span class="nm"><code>{safe}</code></span>'
            f'<span class="meta">{meta}</span>'
            f'<span class="acts"><form class="inline" method="post" '
            f'action="{base}/profiles/default">'
            f'<input type="hidden" name="name" value="{safe}">{star}</form>'
            f'<form class="inline" method="post" '
            f'action="{base}/profiles/delete" '
            f'onsubmit="return confirm({confirm_js});">'
            f'<input type="hidden" name="name" value="{safe}">'
            f'<button type="submit" class="icon idanger" aria-label="Delete" '
            f'title="Delete profile {safe}">{ICON_TRASH}</button></form></span>'
            f'</summary><div class="fold">'
            f'<form method="post" action="{base}/profiles/set">'
            f'<input type="hidden" name="name" value="{safe}">'
            f'<div class="row profile-row">'
            f'<select name="HARNESS" aria-label="Assistant for {safe}" required>'
            f'{render_harness_options(res.get("HARNESS") or "")}</select>'
            f'<span class="combo">'
            f'<input type="text" name="MODEL" value="{html.escape(res.get("MODEL") or "")}" '
            f'placeholder="model" class="pmodel" autocomplete="off" '
            f'spellcheck="false" data-model-input aria-autocomplete="list" '
            f'aria-label="Model for {safe}">'
            f'<ul class="ac" hidden></ul></span>'
            f'<select name="EFFORT" aria-label="Reasoning level for {safe}">'
            f'{render_effort_options(res.get("EFFORT") or "")}</select>'
            f'<button type="submit" class="btn">Save</button></div>'
            f'<div class="row prompt-row"><textarea name="SYSTEM_PROMPT" rows="2" '
            f'spellcheck="false" placeholder="instructions" '
            f'aria-label="Instructions for {safe}">{prompt_val}</textarea></div>'
            f'</form>'
            f'<div class="kv-head"><p class="sub-head">Harness environment</p>'
            f'<button type="button" class="btn" data-kv-add="env" '
            f'data-kv-profile="{safe}">Add</button></div>'
            f'<p class="note">Variables the assistant itself starts with: API '
            f'keys, endpoint URLs and other settings that control how it runs. '
            f'The assistant and every tool it runs can read them, and so can '
            f'other sessions under the same account. Do not use profiles to '
            f'separate trusted and untrusted work. Values are hidden here.</p>'
            f'{env_list}'
            f'{secret_half}'
            f'</div></details></li>'
        )
    body = "".join(rows) if rows else (
        '<li class="empty">No profiles yet. Add one, or start a session '
        'with &quot;shell (no assistant)&quot;.</li>')
    return '<ul class="tbl"><li class="tbl-head">Profile</li>' + body + "</ul>"


def display_cwd(value):
    """Compact working-directory label for a session row: "~" for the
    default (stored None), and an absolute path is shown home-relative
    (~/foo) when it sits under HOME."""
    if not value:
        return "~"
    if value == HOME_DIR:
        return "~"
    if value.startswith(HOME_DIR + os.sep):
        return "~/" + value[len(HOME_DIR) + 1:]
    return value


def render_sessions(subs=None):
    """The Sessions panel. With `subs` (name -> webhook_view() entry) each
    row folds open onto that session's own subscriptions: a subscription
    is read as "what does THIS session receive", and a separate list of
    rows tagged with a session name made the reader do that join by eye."""
    entries = {n: v for n, v in read_sessions().items() if SESSION_RE.match(n)}
    base = html.escape(SESS_BASE)
    term = html.escape(TERM_HOME)
    if not entries:
        body = '<li class="empty">No sessions defined.</li>'
    else:
        live = live_sessions()
        items = []
        idle_items = []
        for name in sorted(entries):
            safe = html.escape(name)
            agent = html.escape(str(entries[name].get("agent") or "?"))
            # Which WORKER this session is, when it is more than a bare
            # harness (#321). The registry records the profile NAME, so this
            # answers "what was it started as" even after the profile itself
            # was edited or deleted — which is the honest answer, since the
            # arguments it is running with were resolved at create time.
            prof = entries[name].get("profile")
            prof_tag = ""
            if prof:
                # Its own balanced fragment, not a `</span><span…` splice
                # appended to `agent`: that spliced form was correct only
                # while the caller below wrapped `agent` in exactly one
                # <span>, so moving `agent` into an attribute or a different
                # element would have emitted broken markup with nothing to
                # say so.
                pf = html.escape(str(prof))
                prof_tag = (f'<span class="meta prof-tag" '
                            f'title="Agent profile it was started with">'
                            f'{pf}</span>')
            if session_is_daemon(entries[name]):
                prof_tag = ('<span class="meta prof-tag" '
                            'title="App-created conversations are served '
                            'behind this pane">daemon</span>')
            cwd = html.escape(display_cwd(entries[name].get("workingDirectory")))
            # stopped = listed but deliberately down (clean agent exit or
            # agent-box-session stop); the same route revives it.
            #
            # died = the agent CRASHED and the pane it left behind is a
            # post-mortem shell (issue #516). tmux reports that pane as a
            # live session, so liveness alone said "Running" about a session
            # with no agent in it at all -- which is how a codex Remote
            # Control daemon died on the deployed box with every surface
            # still claiming it was up. Only meaningful while the session IS
            # live: once the pane goes, the supervisor is bringing it back
            # and "Starting" is the true answer.
            dead = crashed_status(entries[name])
            if name in live:
                state = "died" if dead is not None else "live"
            elif entries[name].get("stopped"):
                state = "stopped"
            else:
                state = "starting"
            state_label = {
                "live": "Running",
                "starting": "Starting",
                "stopped": "Stopped",
                "died": "Died",
            }[state]
            # The exit status is all anyone knows about the crash without
            # attaching to the pane, so it goes where the state is read.
            state_tip = ""
            if state == "died":
                how = ("with status %d" % dead) if dead else "with an error"
                state_tip = (
                    ' title="The agent exited %s. The pane is a post-mortem '
                    'shell &mdash; restart it to bring the agent back."' % how
                )
            # One route, two verbs: /sessions/restart clears the stopped
            # flag and kills the pane, so on a session that is already down
            # it only STARTS one. Nothing is running to lose there, and
            # calling that "Restart" behind a "work is lost" prompt asked
            # the operator to accept a risk that does not exist (#241).
            if state == "stopped":
                verb, guard = "Start", ""
            elif state == "died":
                # Same reasoning as the stopped row (#241): the confirm asks
                # the operator to accept losing work that is not there. The
                # verb stays Restart, because the pane IS there and this
                # replaces it.
                verb, guard = "Restart", ""
            else:
                verb = "Restart"
                guard = (f' onsubmit="return confirm(\'Restart {safe}? Any '
                         f'work that has not been saved will be lost.\');"')
            # Download the session's own transcript (issue #248), when the
            # daemon can find one. A GET on a read-only route, so it is a
            # link and not a form — and no button at all for a session with
            # nothing to download, rather than one that 404s. download=
            # keeps the browser from rendering the JSONL in the tab. Safe
            # inside the row's <summary>: a click whose activation target is
            # the link never reaches the summary's own toggle (measured in
            # chromium, and the same rule the Restart button relies on).
            found = transcript_of(name, entries[name])
            topic = transcript_topic(found[0], found[1]) if found else ""
            # A name the user chose beats the opening prompt as the answer
            # to "which conversation is this" (issue #935).
            if found and entries[name].get("agent") == "claude":
                topic = claude_custom_title(found[0]) or topic
            if found:
                # Both halves of "which conversation is this": the opening
                # prompt and when the file was last appended to. html.escape
                # is not decoration here — the topic is a prompt the operator
                # typed, so it reaches an attribute as data (issue #277).
                detail = "%s, last written %s" % (
                    human_size(found[1]), when_written(found[2]))
                if topic:
                    tip = 'Download transcript "%s" (%s)' % (topic, detail)
                else:
                    tip = "Download transcript (%s)" % detail
                tip = html.escape(tip)
                download = (
                    f'<a class="icon" href="{base}/sessions/transcript?name={safe}" '
                    f'download aria-label="{tip}" title="{tip}">{ICON_DOWNLOAD}</a>'
                )
            else:
                download = ""
            # The same answer on the row itself, so choosing does not need a
            # hover: CSS ellipsizes it rather than pushing the actions out.
            if topic:
                shown = html.escape(topic)
                subject = ('<span class="meta topic" title="Conversation: '
                           f'{shown}">{shown}</span>')
            else:
                subject = ""
            # A stopped session has no assistant running, so there is
            # nothing for the prompt to warn about (#1153).
            if state == "stopped":
                del_guard = ""
            else:
                del_guard = (
                    f' onsubmit="return confirm(\'Delete session {safe}? '
                    f'Its running assistant will stop.\');"')
            row = (
                # The name deep-links into that session's own path. No
                # userinfo in the href (issue 56).
                f'<span class="nm">'
                f'<a class="sess" href="{term}{safe}/"><code>{safe}</code></a>'
                f'<span class="meta">{agent}</span>'
                f'{prof_tag}'
                f'<span class="meta" title="Starting folder"><code>{cwd}</code></span>'
                f'{subject}'
                f'<span class="state" data-state="{state}"{state_tip}>{state_label}</span>'
                f'{render_subs_chip(subs, name)}</span>'
                f'<span class="acts">'
                f'{download}'
                f'<form class="inline" method="post" '
                f'action="{base}/sessions/restart"{guard}>'
                f'<input type="hidden" name="name" value="{safe}">'
                f'<input type="hidden" name="back" value="settings">'
                f'<button type="submit" class="btn small">{verb}</button></form>'
                f'<form class="inline" method="post" action="{base}/sessions/delete"'
                f'{del_guard}>'
                f'<input type="hidden" name="name" value="{safe}">'
                f'<input type="hidden" name="back" value="settings">'
                f'<button type="submit" class="icon idanger" aria-label="Delete" '
                f'title="Delete {safe}">{ICON_TRASH}</button></form>'
                f'</span>'
            )
            # Stopped sessions stay listed for their transcripts, but go in
            # a fold of their own, closed by default (issue #1163).
            target = idle_items if state == "stopped" else items
            if subs is None:
                target.append(f"<li>{row}</li>")
            else:
                # data-fold is the handle the live feed's DOM swap restores
                # an open row by; without it every session state change
                # would shut a fold the operator had just opened.
                target.append(
                    f'<li class="foldrow"><details data-fold="subs-{safe}">'
                    f'<summary>{row}</summary>'
                    f'{render_session_subs(subs.get(name), name)}'
                    f'</details></li>'
                )
        if idle_items:
            items.append(
                '<li class="foldrow inactive-fold"><details data-fold="sessions-inactive">'
                f'<summary>Inactive sessions ({len(idle_items)})</summary>'
                '<ul class="tbl sessions subs">' + "".join(idle_items) + '</ul>'
                '</details></li>'
            )
        body = "".join(items)
    return '<ul class="tbl sessions"><li class="tbl-head">Session</li>' + body + "</ul>"


WEBHOOK_STATES = {
    # label, and the note the operator needs to read the row correctly.
    # Every state but "listening" delivers nothing; the note says how it
    # got there, because "unsubscribed from everything" and "never
    # subscribed" invite different next moves.
    #
    # None of it names the filter FILE. That a subscription is a line in a
    # JSON file is this daemon's business and webhook.py's; the operator
    # reading the row is being told what the session receives.
    "listening": ("receiving events", ""),
    "empty": (
        "event notifications off", "This session is not receiving events."),
    "absent": (
        "event notifications off",
        "This session has not been connected to any events."),
    "invalid": (
        "event setup error",
        "This session's event settings cannot be read, so it is not receiving "
        "events. Subscribe again to replace them, or select Clear to remove "
        "them."),
    "off": (
        "event notifications paused", "Events are paused for this session."),
    "unknown": (
        "event status unavailable",
        "Could not read this session's event settings."),
}


def render_subs_chip(subs, name):
    """The one thing a session's row says about its webhooks while folded:
    how many topics it receives, or which kind of nothing."""
    if subs is None:
        return ""
    sub = subs.get(name)
    if sub is None:
        return ""
    count = len(sub["topics"])
    if sub["state"] == "listening":
        label = "1 event notification" if count == 1 else "%d event notifications" % count
    else:
        # A muted session HAS topics and receives none of them, so the
        # count would be the one thing the row must not say.
        label = WEBHOOK_STATES.get(sub["state"], WEBHOOK_STATES["unknown"])[0]
    return f'<span class="meta subs-chip">{html.escape(label)}</span>'


def display_event_expiry(value):
    """Turn the receiver's terse duration into a self-explanatory label."""
    value = str(value or "").strip()
    if not value:
        return ""
    if value.lower().startswith("never"):
        return "Always active"
    return "Expires in " + value


def render_session_subs(sub, name):
    """The fold under one session row: its topics, and the state line that
    says why there are none. Its last row drops the whole filter file,
    which is the only cleanup an empty or unparseable one has — the CLI's
    unsubscribe takes a topic, and neither of those has one to name."""
    safe = html.escape(name)
    # Only the hint: the state's LABEL is already the chip on the summary
    # line, and a fold that opens onto the word it was folded under says
    # nothing.
    hint = WEBHOOK_STATES.get(
        (sub or {}).get("state") or "unknown", WEBHOOK_STATES["unknown"])[1]
    rows = []
    for entry in (sub or {}).get("topics") or []:
        topic = str(entry.get("topic") or "")
        if topic:
            rows.append(render_webhook_row(
                topic,
                [display_event_expiry(entry.get("expiresIn"))],
                str(entry.get("note") or ""),
                sub["key"],
                dispatch=False,
                watch_name=str(entry.get("name") or ""),
            ))
    if sub and sub["file"]:
        # Two labels, because one word cannot be honest about both cases:
        # a session with topics is being unsubscribed from them, and one
        # without is having a leftover state cleared. Neither says "file".
        count = len(sub["topics"])
        if count:
            label = "Stop all notifications"
            ask = ("Stop all event notifications for %s? This removes %d rule%s."
                   % (name, count, "" if count == 1 else "s"))
        else:
            label = "Clear"
            ask = "Clear the unreadable event settings for %s?" % name
        forget = (
            f'<form class="inline" method="post" action="{html.escape(BASE)}/webhooks/forget" '
            f'onsubmit="return confirm(\'{html.escape(ask, quote=True)}\');">'
            f'<input type="hidden" name="name" value="{safe}">'
            f'<button type="submit" class="btn small danger-btn" '
            f'title="{html.escape(ask, quote=True)}">{label}</button></form>'
        )
    else:
        forget = ""
    # A listening session needs no hint: the topics are right above and
    # the button says what it does, so the last row is just the action.
    note = f'<span class="note wh-note">{html.escape(hint)}</span>' if hint else ""
    rows.append(
        f'<li class="sub-state"><span class="nm wh">{note}</span>'
        f'<span class="acts">{forget}</span></li>'
    )
    return '<ul class="tbl subs">' + "".join(rows) + "</ul>"


def render_webhook_row(topic, meta, note, key, dispatch, fold="", watch_name="", editor=""):
    """One subscription row: what it is, why it exists, and its delete.
    Every row this renders names a topic, so every row can drop it.

    `fold` is text the row hides behind a disclosure — what a standing watch
    launches (#259): the agent CLI and its arguments, then the prompt. Too
    long to sit on the row itself and too useful to leave off the page."""
    base = html.escape(BASE)
    safe_topic = html.escape(topic)
    safe_name = html.escape(watch_name)
    label = safe_topic + (" / " + safe_name if watch_name else "")
    fold_key = safe_topic + ("#" + safe_name if watch_name else "")
    bits = "".join(
        f'<span class="meta">{html.escape(b)}</span>' for b in meta if b
    )
    note_html = (
        f'<span class="note wh-note">{html.escape(note)}</span>' if note else ""
    )
    item_name = "automatic session rule" if dispatch else "event notification rule"
    row = (
        f'<span class="nm wh"><code>{label}</code>{bits}{note_html}</span>'
        f'<span class="acts">'
        f'<form class="inline" method="post" action="{base}/webhooks/unsubscribe" '
        f'onsubmit="return confirm(\'Delete the {item_name} for {safe_topic}?\');">'
        f'<input type="hidden" name="topic" value="{safe_topic}">'
        f'<input type="hidden" name="watch_name" value="{safe_name}">'
        f'<input type="hidden" name="key" value="{html.escape(key)}">'
        f'<input type="hidden" name="dispatch" value="{"1" if dispatch else ""}">'
        f'<button type="submit" class="icon idanger" aria-label="Delete" '
        f'title="Delete {item_name} for {safe_topic}">{ICON_TRASH}</button></form>'
        f'</span>'
    )
    if not fold and not editor:
        return f"<li>{row}</li>"
    # Same fold shape as a session row (data-fold and all, so the live
    # feed's DOM swap restores an open one). The label inside says which
    # parts of the prompt an event fills in; without it the placeholders
    # read as text the session would really receive.
    return (
        f'<li class="foldrow"><details data-fold="watch-{fold_key}">'
        f'<summary title="Show what this rule starts">{row}</summary>'
        f'<div class="wh-prompt"><p class="note">A matching event starts a new '
        f'session with the setup and instructions shown below. Text in '
        f'&lt;&hellip;&gt; comes from the event.</p>'
        f'<pre>{html.escape(fold)}</pre></div>{editor}'
        f'</details></li>'
    )


def copy_button(what, value=None, secret_url=None):
    """A one-click copy for a value the operator has to paste elsewhere.

    Either `value` — text already in the page, copied straight from the
    attribute — or `secret_url`, a route the button fetches on the click
    (which is how a secret gets copied without being rendered).

    Takes VALUES and escapes them here, rather than an `attrs` fragment
    the caller assembles: a parameter that is raw markup makes escaping
    the caller's job to remember every time, on a button whose whole
    purpose is handling credentials (#421 review). Both icons ship inside
    it and CSS picks which one shows, so the "copied" tick needs no icon
    markup in the script."""
    attr = ('data-copy="%s"' % html.escape(value, quote=True) if value
            else 'data-secret-url="%s"' % html.escape(secret_url or "", quote=True))
    return (
        '<button type="button" class="icon icopy" %s '
        'aria-label="Copy %s" title="Copy to clipboard">'
        '<span class="ci">%s</span><span class="co">%s</span></button>'
        % (attr, html.escape(what, quote=True), ICON_COPY, ICON_CHECK)
    )


def rotate_form(source):
    """Replace one source's secret, from the page.

    A form, not a fetch button: with no JS it still works, like every
    other action here. The confirm() is not ceremony — this is a hard
    cutover (see webhook_rotate()), so the dialog is where someone finds
    out that the sender has to be updated before it says the words on a
    banner they have already triggered."""
    safe = html.escape(source)
    return (
        '<form class="inline" method="post" action="%s/webhooks/rotate" '
        'onsubmit="return confirm(\'Replace the %s secret? Events will stop '
        'until you update the connected service, and some missed events may '
        'not be retried.\');">'
        '<input type="hidden" name="source" value="%s">'
        '<button type="submit" class="icon ismall" '
        'aria-label="Replace the %s secret" '
        'title="Create a new secret">Replace</button></form>'
        % (html.escape(BASE), safe, safe, safe)
    )


def render_webhook_endpoint():
    """What to register in the sender: the payload URL and the secret,
    per configured source, each with a copy button.

    Both were previously reachable only by running `agent-box-webhook
    setup`/`url` inside a session, which is the wrong place for them:
    registering a webhook is a browser job, done with the sender's own
    settings open in the next tab, by an operator who may have no shell
    here at all — and the two values are pasted, not read, so the button
    matters as much as the value.

    A row per configured source, because the per-source path is what the
    sender's Payload URL field wants, and the default source's row says
    so — a URL registered with no source on the end routes there. With no
    source configured there is nothing to paste yet, and saying so is
    more use than printing a URL that rejects every delivery.

    The secret is NOT rendered: the row shows a mask, and Show/Copy fetch
    it from {BASE}/webhooks/secret on the click. Same reasoning as
    webhook_secret() — the value is the operator's to have, but a value
    that is not in the HTML cannot leak through a screenshot of this page
    or through the live feed's DOM swaps."""
    if not WEBHOOK_URL:
        return ""
    # Raw values, escaped at the point of use — copy_button() and
    # rotate_form() take values, not markup, and escape their own.
    endpoint = WEBHOOK_URL.rstrip("/")
    base = html.escape(endpoint)
    default, names = webhook_sources()
    rows = []
    for name in names:
        safe = html.escape(name)
        secret_route = (BASE + "/webhooks/secret?source="
                        + urllib.parse.quote(name, safe=""))
        # Naming the default is not decoration: a URL registered with no
        # source on the end routes to it, so this is the one row that also
        # explains an endpoint someone pasted bare months ago.
        tag = (" &middot; default service"
               if name == default else "")
        rows.append(
            '<li><span class="nm wh"><code>%s/%s</code>'
            '<span class="meta">%s%s</span>'
            '<span class="wh-secret"><span class="meta">Secret</span>'
            '<code data-secret-out>%s</code>'
            '<button type="button" class="icon ismall" data-reveal '
            'data-secret-url="%s" aria-label="Show the %s secret" '
            'title="Show the secret">Show</button>%s%s</span>'
            '</span>'
            '<span class="acts">%s</span></li>'
            % (base, safe, safe, tag,
               SECRET_MASK, html.escape(secret_route, quote=True), safe,
               copy_button("the %s secret" % name, secret_url=secret_route),
               rotate_form(name),
               copy_button("the %s payload URL" % name,
                           value="%s/%s" % (endpoint, name)))
        )
    if not rows:
        # Prose, not a one-row table: the table's job is to list the
        # senders that exist, and there are none to list.
        return WEBHOOK_ENDPOINT_EMPTY_TPL.format(base=base)
    return WEBHOOK_ENDPOINT_TPL.format(
        rows=('<ul class="tbl"><li class="tbl-head">Webhook URL</li>'
              + "".join(rows) + "</ul>")
    )


def display_hook_profile(profile, missing):
    """The one-line answer to "what does this watch start" (#582), for the
    row itself rather than the fold an operator has to open to find it.
    `missing` being non-empty even when `profile` resolved is exactly the
    case --preamble already reports via IGNORED - the watch's own name was
    unusable and a less specific one took over - so it says so here too,
    rather than only in the fold's prose."""
    bit = ("Profile: %s" % profile if profile
           else "No profile - box default agent")
    if missing:
        bit += " (%s not found)" % ", ".join("'%s'" % m for m in missing)
    return bit


def render_webhooks(watches):
    """The standing watches. Session subscriptions are NOT here: they
    belong to a session and are folded into its row above. A standing
    watch belongs to no session — it spawns one — so this list is where
    it can be seen at all.

    The note is NOT on the row (#259). A watch note is written for the
    session the watch spawns — the dispatcher quotes it into that session's
    prompt — so on the row it is a paragraph of someone else's briefing,
    and the panel's own description already says what a standing watch is.
    The fold carries the whole prompt instead, note included, in the frame
    that explains why that wording exists."""
    rows = []
    stamp = hook_args_stamp()
    failed = watches is None   # the shared probe did not answer
    for entry in watches or []:
        topic = str(entry.get("topic") or "")
        if topic.startswith("email:") and entry.get("name") == "email-address":
            continue  # Managed together with SMTP acceptance in the address editor.
        if not topic:
            continue
        note = str(entry.get("note") or "")
        prompt = hook_preamble(topic, note, stamp, str(entry.get("name") or ""))
        profile, missing = hook_resolved_profile(topic, note, stamp, str(entry.get("name") or ""))
        rows.append(render_webhook_row(
            topic,
            [display_event_expiry(entry.get("expiresIn")),
             display_hook_profile(profile, missing)],
            # Only when the prompt could not be rendered: then the note is
            # the one thing left that says why this watch exists.
            "" if prompt else note,
            # A standing watch is shared, so any key edits the same list.
            webhook_key(""),
            dispatch=True,
            fold=prompt,
            watch_name=str(entry.get("name") or ""),
            editor=render_watch_editor(entry),
        ))
    if failed:
        rows.append('<li class="empty">Automatic session rules could not be read.</li>')
    elif not rows:
        rows.append('<li class="empty">No automatic session rules.</li>')
    return ('<div class="sec-head"><h3>Automatic session rules</h3>'
            '<button type="button" class="btn" data-toggle="watch-editor" aria-controls="watch-editor" aria-expanded="true">Add rule</button></div>'
            + render_watch_editor() + '<ul class="tbl">'
            + "".join(rows) + "</ul>" + render_email_addresses())


EMAIL_COMMAND = "/etc/agent-box/bin/agent-box-email"


def email_cli(args):
    """All Settings address changes use the same validated CLI as a session."""
    return subprocess.run([EMAIL_COMMAND, "addresses", *args],
                          capture_output=True, text=True, timeout=40)


EMAIL_CONFIG = "/etc/agent-box/email.json"
EMAIL_REGISTRY_ROOT = "/var/lib/agent-box-email/addresses"


def email_list_files():
    """What `addresses list` is a function of: the configuration and this
    user's registry."""
    return [EMAIL_CONFIG,
            os.path.join(EMAIL_REGISTRY_ROOT, USER, "addresses.json")]


def email_list_text():
    """The registry as the CLI prints it, or None when it would not list."""
    try:
        result = email_cli(["list"])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        json.loads(result.stdout)
    except ValueError:
        return None   # malformed output is not an answer worth keeping
    return result.stdout


def render_email_addresses():
    if not os.path.isfile(EMAIL_CONFIG):
        return ""
    try:
        text = PROBES.get("email", email_list_files(), email_list_text)
        if text is None:
            raise ValueError("email registry unavailable")
        data = json.loads(text)
    except (OSError, ValueError, subprocess.SubprocessError):
        return '<h3 id="email">Email addresses</h3><p class="note">Email addresses are unavailable.</p>'
    esc = html.escape
    profiles = read_profiles()

    def editor(address="", route=None):
        route = route or {}
        selected = route.get("profile", "")
        choices = sorted(set(profiles) | ({selected} if selected else set()))
        options = '<option value="">Choose a profile</option>' + "".join(
            '<option value="%s"%s>%s</option>' % (
                esc(p), " selected" if p == selected else "",
                esc(p + (" (missing)" if p not in profiles else ""))) for p in choices)
        return (
            '<form method="post" action="%s/email/set">' % esc(BASE)
            + '<label>Email address<input name="address" type="email" required maxlength="320" value="%s" '
              'placeholder="%s+github@%s"%s></label>' % (
                  esc(address), esc(data["user"]), esc(data["domains"][0]), " readonly" if address else "")
            + '<label>Purpose<input name="purpose" required maxlength="500" value="%s" '
              'placeholder="Triage GitHub notifications"></label>' % esc(route.get("purpose", ""))
            + '<label>Worker profile<select name="profile" required>%s</select></label>' % options
            + '<label>Batching window (seconds)<input name="batch_seconds" type="number" required '
              'min="1" max="3600" value="%s"></label>' % route.get("batchSeconds", 60)
            + '<button class="btn small" type="submit">%s</button></form>' % (
                "Save and enable" if address else "Add address"))

    rows = []
    for address, route in sorted(data["addresses"].items()):
        safe = esc(address)
        heading = (
            '<li class="foldrow prof-row"><details class="watch-editor" data-fold="email-%s">'
            '<summary><span class="nm"><code>%s</code></span><span class="meta">%s</span></summary>'
        ) % (safe, safe, "Deferred" if route.get("pending") else "Receiving" if route["enabled"] else "Disabled")
        disable = ""
        if route["enabled"] or route.get("pending"):
            disable = (
                '<form method="post" action="%s/email/disable">' % esc(BASE)
                + '<input type="hidden" name="address" value="%s">' % safe
                + '<button class="btn small" type="submit">Disable reception</button></form>')
        rows.append(heading + '<div class="fold"><p>%s</p>' % esc(route["purpose"])
                    + editor(address, route) + disable + '</div></details></li>')
    return ('<div class="sec-head"><h3 id="email">Email addresses</h3>'
            '<button type="button" class="btn" data-toggle="email-editor" aria-controls="email-editor" aria-expanded="true">Add email address</button></div>'
            '<p class="note">Only registered, enabled addresses receive mail. Each address has its own purpose '
            'and worker profile. The batching window groups notifications before starting a session. '
            'Disabling reception keeps the handler for mail already accepted. '
            'An incomplete handler update defers new mail until it is saved successfully.</p>'
            + '<div id="email-editor" class="editor watch-editor">' + editor() + '</div>'
            + '<ul class="tbl">' + ("".join(rows) or '<li class="empty">No email addresses registered.</li>')
            + '</ul>')


def render_reboot_line():
    """Why a reboot is worth pressing, or nothing at all.

    A red button with no reason gets pressed out of curiosity; one that
    answers a question the box is already asking gets pressed when it
    should be. So the card stays silent until the distro says a reboot
    would apply something, and then names what.
    """
    pending, packages = reboot_pending()
    if not pending:
        return ""
    reason = ""
    if packages:
        reason = " (" + html.escape(", ".join(packages)) + ")"
    return ("<br><strong>A restart is required</strong>" + reason
            + " &mdash; restart agent-box to finish installing the update.")


def render_restart_banner(settings_href):
    """A persistent red banner while the distro says a restart is waiting.

    The reason used to live only in the Maintenance card at the bottom of
    Settings, which nobody opens (issue #1044). Unlike the action banner
    it has no dismiss: it clears itself when the marker file goes away,
    which is the only thing that should clear it.
    """
    pending, packages = reboot_pending()
    if not pending:
        return ""
    reason = ""
    if packages:
        reason = " (" + html.escape(", ".join(packages)) + ")"
    return (
        '<div class="msg msg-restart" data-kind="error" role="alert">'
        '<span class="msg-text"><strong>A restart is required</strong>'
        + reason + ' to finish installing an update. '
        + (f'<a href="{html.escape(settings_href, quote=True)}">'
           'Open Settings &rarr; Maintenance to restart agent-box</a>.'
           if REBOOT_CMD else
           'Ask the administrator of this box to restart it.')
        + '</span></div>')


def render_update_line():
    """Running rev plus a progressively enhanced GitHub update status.

    REV is a full git sha; the label shows the usual short form. Empty
    when the module didn't pass a rev (selfUpdate off — but then the
    whole Update card is hidden anyway). Without JavaScript, the user
    still gets a direct GitHub comparison link.
    """
    if not REV:
        return ""
    label = f"<code>{html.escape(REV[:12])}</code>"
    if REPO:
        url = html.escape(f"https://github.com/{REPO}/commit/{REV}")
        label = f'<a href="{url}">{label}</a>'
    line = " Installed version: " + label + "."
    if not REPO:
        return line
    repo = html.escape(REPO)
    rev = html.escape(REV)
    compare_url = html.escape(f"https://github.com/{REPO}/compare/{REV}...HEAD")
    return (
        line
        + f' <span id="update-status" class="update-state" aria-live="polite" '
          f'data-repo="{repo}" data-rev="{rev}" data-compare-url="{compare_url}">'
          f'<a href="{compare_url}">Check GitHub for changes</a>.</span>'
    )


def render_connect_card(state):
    """One flow's row, plus the wizard step under it while a sign-in is
    in flight. Rendered server-side on purpose: the tmux session is the
    only state, so a reload, a second tab or a daemon restart all show
    the same step — and the page keeps working without JavaScript.

    The row folds like a session row (issue #449): the connection list
    only grows, so a card with nothing to say must take one line, not a
    full paragraph. It opens by default only while it needs the operator
    right now — see the `open_now` rule below — so pressing "Sign in"
    never lands on a page where the wizard it just started is invisible
    until the row is expanded by hand."""
    base = html.escape(BASE)
    flow_id = html.escape(state["id"])
    pill = {
        "connected": ("live", "Signed in" + (" — " + html.escape(state["detail"])
                                             if state["detail"] else "")),
        "waiting": ("starting", "Waiting for you"),
        "starting": ("starting", "Starting…"),
        "failed": ("failed", "Not signed in"),
        "expired": ("failed", "Sign-in expired"),
        "exchanging": ("starting", "Finishing sign-in&hellip;"),
        "idle": ("stopped", "Not signed in"),
        "checking": ("stopped", "Checking&hellip;"),
    }[state["state"]]
    if flow_id == "whatsapp":
        if state["state"] == "connected":
            pill = ("live", "Connected")
        elif state["state"] in ("idle", "failed"):
            pill = ("stopped", "Not linked" if not state["detail"] else "Connecting")
    if not state["installed"] and state["state"] in ("idle", "checking",
                                                     "failed"):
        # "Not signed in" would be a half-truth for a CLI that is not even
        # here; the distinction matters because the fix is different (wait
        # for a download, not go through an OAuth flow).
        pill = ("stopped", "Not installed")
    if not state["installed"] and state["state"] == "starting":
        # The pane is running the nix profile add from connect_start's
        # prelude, not the CLI itself yet — "Starting…" reads as a quick
        # sign-in about to appear, when what is actually happening is a
        # download that can take a few minutes (issue #577).
        pill = ("starting", "Installing&hellip;")
    if state["state"] in ("waiting", "starting", "exchanging"):
        label, confirm = None, False
    elif state["blocked"]:
        label, confirm = None, False
    elif state["state"] == "connected":
        # A CLI that stays open after signing in (agy) with stored
        # credentials opens its TUI with no sign-in screen, so "Sign in
        # again" would report success without any new sign-in, and the
        # card has no sign-out to clear the credential first. Offer
        # nothing rather than a button that cannot do what it says.
        if (connect_flow(state["id"]) or {}).get("exits", True):
            label, confirm = "Sign in again", state["destructive"]
        else:
            label, confirm = None, False
    elif not state["installed"]:
        # The CLI is not on this box yet (issue #416). Same button, same
        # pane — it just fetches first, and the label says so rather than
        # letting a several-minute download look like a hung sign-in.
        # A missing CLI is not a missing credential: a harness is fetched
        # on demand and its stored token outlives the binary, so a
        # destructive flow mid-probe keeps its guard here for the same
        # reason it does below — an unanswered probe is a guess, and a
        # guess must not be what skips the confirmation.
        label, confirm = ("Install & sign in",
                          state["state"] == "checking" and state["destructive"]) \
            if state["installable"] else (None, False)
    else:
        # "checking" falls in here too, on purpose. connect_status() never
        # blocks the render (a slow or unreachable network must not hold
        # the whole settings page hostage for a status pill), so EVERY
        # card starts "checking" on a cold cache and reverts to it whenever
        # CONNECT_STATUS_TTL lapses between renders — which is often, since
        # a probe is only as fresh as the last page load. The button used
        # to disappear for that whole window: nothing to click, no error,
        # no request, until the poll a beat later swapped the real button
        # back in. A quick operator hits that gap on nearly every reload,
        # and unevenly — gh's probe answers faster than claude's or
        # codex's, which is why only the GitHub card ever seemed to work.
        # connect_start() does not read this cache either way, so offering
        # the button is safe; the one thing it must not do is skip a
        # destructive flow's confirmation on the strength of a guess, so
        # that guard stays armed until the probe actually clears it.
        label, confirm = "Sign in", (state["state"] == "checking" and state["destructive"])
    if flow_id == "whatsapp":
        label = None  # The pairing form needs a phone field inside the card.
    action = ""
    if label:
        guard = ""
        if confirm:
            guard = (' onsubmit="return confirm(\'Sign in again? The current '
                     'credential is dropped as the new sign-in starts.\');"')
        action = (
            f'<form class="inline" method="post" action="{base}/connect/start"{guard}>'
            f'<input type="hidden" name="flow" value="{flow_id}">'
            f'<button type="submit" class="btn small">{label}</button></form>'
        )
    logout = ""
    if state.get("removable"):
        logout_label = "Unlink" if flow_id == "whatsapp" else "Sign out"
        if flow_id == "whatsapp":
            question = ("Unlink WhatsApp from this box? This stops the bridge and "
                        "deletes its linked-device keys, queued messages and routing state.")
        else:
            question = ("Sign out of %s on this box? This removes its stored sign-in "
                        "and matching API keys. Running sessions may need a restart."
                        % state["label"])
        logout = (
            f'<form class="inline" method="post" action="{base}/connect/logout" '
            f'onsubmit="return confirm(\'{html.escape(question, quote=True)}\');">'
            f'<input type="hidden" name="flow" value="{flow_id}">'
            f'<button type="submit" class="btn small danger-btn">{logout_label}</button>'
            '</form>')
    head = (
        f'<div class="conn-head"><strong>{html.escape(state["label"])}</strong>'
        f'<span class="acts"><span class="state" data-state="{pill[0]}">{pill[1]}</span>'
        f'{action}{logout}</span></div>'
    )
    note = state["note"]
    if (state["state"] == "connected"
            and not (connect_flow(flow_id) or {}).get("exits", True)):
        # The head offers neither "Sign in again" nor "Sign out" for such
        # a CLI, so say how to switch accounts.
        note += (' To use another account, run /logout in a session that '
                 'runs it, then sign in here again.')
    if not state["installed"] and state["installable"]:
        note += (' The first sign-in also installs this tool and may take a '
                 'few minutes.')
    step = render_connect_step(state)
    if state["blocked"]:
        step = ('<div class="conn-step"><p class="note">Add a session above '
                'before signing in.</p></div>')
    warn = ""
    if state["shadow"]:
        keys = ", ".join("<code>%s</code>" % html.escape(k) for k in state["shadow"])
        warn = (
            f'<div class="conn-step"><p class="note conn-warn">{keys} is set '
            f'under API keys and secrets. Sessions will use that value instead '
            f'of the account shown here.</p></div>'
        )
    workspace = render_defang_workspace_field(state)
    # Open on anything the operator has to act on or read right now: a flow
    # mid-run, a fresh error, the "no session to sign in from" note, or a
    # shadow-env warning (it renders inside this same <details>, so a
    # closed card would hide it). Idle and connected cards with nothing
    # else to say stay closed (issue #449).
    open_now = (
        state["state"] in ("waiting", "starting", "checking", "exchanging")
        or (state["state"] in ("failed", "expired", "connected") and state["error"])
        or state["blocked"]
        or state["shadow"]
        or (len(state.get("workspaces") or []) > 1
            and not state.get("workspace_configured"))
    )
    return (
        f'<li class="foldrow conn-row">'
        f'<details data-fold="conn-{flow_id}"{" open" if open_now else ""}>'
        f'<summary>{head}</summary><p class="note">{note}</p>{step}{workspace}{warn}'
        f'</details></li>'
    )


def render_connect_step(state):
    """The wizard body: what the user has to do right now."""
    base = html.escape(BASE)
    flow_id = html.escape(state["id"])
    cancel = (
        f'<form class="inline" method="post" action="{base}/connect/cancel">'
        f'<input type="hidden" name="flow" value="{flow_id}">'
        f'<button type="submit" class="btn small">Cancel</button></form>'
    )
    if flow_id == "whatsapp":
        if state["state"] == "waiting" and (state["code"] or state.get("qr")):
            qr = state.get("qr")
            parts = ['<div class="conn-step">']
            if qr:
                parts.append(
                    '<p class="note">On your phone, open WhatsApp &rarr; Linked '
                    'devices &rarr; Link a device, then scan this QR code. It '
                    'refreshes by itself.</p>'
                    f'<div class="conn-qr" role="img" aria-label="WhatsApp pairing QR code" '
                    f'data-qr="{html.escape(qr, quote=True)}"></div>')
            if state["code"]:
                code = state["code"]
                shown = (code[:4] + "-" + code[4:]
                         if re.fullmatch(r"[A-Z0-9]{8}", code) else code)
                lead = ("Or, if you cannot scan, choose " if qr else
                        "On your phone, open WhatsApp &rarr; Linked devices "
                        "&rarr; Link a device, then choose ")
                parts.append(
                    f'<p class="note">{lead}Link with phone number instead '
                    'and enter this code:</p>'
                    f'<p><code class="conn-code">{html.escape(shown)}</code>'
                    f'{copy_button("the pairing code", value=code)}</p>')
            parts.append(cancel + '</div>')
            return "".join(parts)
        if state["state"] in ("starting", "exchanging", "waiting"):
            return ('<div class="conn-step"><p class="note">Preparing the '
                    'WhatsApp device link&hellip;</p>' + cancel + '</div>')
        if state["state"] == "connected":
            user = html.escape(pwd.getpwuid(os.getuid()).pw_name)
            return (
                '<div class="conn-step"><p class="note">The linked device is '
                f'connected. Start each Message Yourself message with <code>@{user} </code>; '
                'it goes to the session the router chooses, and a new topic starts a new '
                'session. Send '
                f'<code>@{user} /target NAME</code> to pin one session, or '
                f'<code>@{user} /target auto</code> to route again.</p>'
                f'<form method="post" action="{base}/connect/configure" class="row conn-form">'
                f'<input type="hidden" name="flow" value="{flow_id}">'
                f'{render_whatsapp_profile_field()}'
                '<button type="submit" class="btn">Save routing</button></form></div>')
        if state["detail"]:
            return ('<div class="conn-step"><p class="note">'
                    + html.escape(state["detail"]) + '</p></div>')
        saved_phone = re.sub(
            r"\D", "", as_dict(load(ENV_FILE)).get("LOCAL_WHATSAPP_PHONE", ""))
        required = "" if 7 <= len(saved_phone) <= 15 else " required"
        return (
            f'<div class="conn-step"><form method="post" action="{base}/connect/start" '
            'class="row conn-form">'
            f'<input type="hidden" name="flow" value="{flow_id}">'
            '<label class="field conn-field conn-country"><span class="note">Country code</span>'
            '<input type="tel" name="phone_country" data-draft="wa-country" autocomplete="tel-country-code" '
            'inputmode="tel" maxlength="4" pattern="\\+[0-9]{1,3}" '
            f'value="+1" aria-label="WhatsApp country calling code"{required}></label>'
            '<label class="field conn-field conn-national"><span class="note">WhatsApp '
            'number</span><input type="tel" name="phone" data-draft="wa-phone" autocomplete="tel-national" '
            'inputmode="tel" enterkeyhint="go" placeholder="(555) 123-2435" '
            f'aria-label="WhatsApp national phone number"{required}></label>'
            f'{render_whatsapp_profile_field()}'
            '<button type="submit" class="btn">Pair device</button></form>'
            '<p class="note">Enter a country code and phone number to pair a new number. '
            'You can include punctuation. Keep the country code in its own field so '
            'autofill leaves it in place. Leave both fields blank to use the number saved '
            'under Secrets.</p></div>'
        )
    if state["state"] == "starting":
        verb = ("Installing" if not state["installed"]
                else "Starting the sign-in")
        return (f'<div class="conn-step"><p class="note">{verb}'
                f'&hellip;</p>{cancel}</div>')
    if state["state"] == "exchanging":
        return ('<div class="conn-step"><p class="note">Sign-in complete. '
                'Checking the connection&hellip;</p></div>')
    if state["state"] in ("failed", "expired", "connected") and state["error"]:
        return (f'<div class="conn-step"><p class="note conn-error">'
                f'{html.escape(state["error"])}</p></div>')
    if state["state"] != "waiting":
        return ""
    url = html.escape(state["url"], quote=True)
    # Code BEFORE link, when there is one. The user has to arrive at the
    # sign-in page with the code already on the clipboard: sending them to
    # the page first means coming back to this one to copy it, and on a
    # phone that is a tab switch in each direction. So the copy button is
    # step 1 and the link is step 2, in the order the hands move.
    parts = []
    step = 1
    if state["code"]:
        parts.append(
            f'<p class="note"><strong>{step}.</strong> Copy this code: '
            f'<code class="conn-code">{html.escape(state["code"])}</code>'
            f'{copy_button("the pairing code", value=state["code"])}</p>'
        )
        step += 1
    # Three flows, three endings. A code shown HERE (codex, gh) is carried
    # to the page; a code the PAGE mints (claude, which shows none in the
    # pane) is carried back, so the link must say to bring one home rather
    # than "approve the request" over a paste-back field. Only a flow with
    # neither (defang polls the auth server itself) really is just an
    # approval.
    if state["code"]:
        opens = "and paste the code"
    elif state["needs_code"]:
        opens = "and copy the code it shows"
    else:
        opens = "and approve the request"
    parts.append(
        f'<p class="note"><strong>{step}.</strong> '
        f'<a href="{url}" target="_blank" rel="noopener noreferrer">'
        f'Open the sign-in page</a> {opens}.</p>'
    )
    step += 1
    if state["needs_code"]:
        parts.append(
            f'<form method="post" action="{base}/connect/code" class="row conn-form">'
            f'<input type="hidden" name="flow" value="{flow_id}">'
            f'<label class="field conn-field"><span class="note">'
            f'<strong>{step}.</strong> Paste the code the page gives you back'
            f'</span>'
            f'<input type="password" name="code" autocomplete="off" required '
            f'placeholder="code from the sign-in page"></label>'
            f'<button type="submit" class="btn">Submit code</button></form>'
        )
    parts.append(cancel)
    return '<div class="conn-step">' + "".join(parts) + "</div>"


def connect_fingerprint(states=None):
    """Short digest of every connect flow's state - what connectPoll
    compares {BASE}/status's answer against before paying for the full
    page fetch that used to run unconditionally every 2.5s while busy."""
    if states is None:
        keys = read_keys()
        tmux_state = tmux_sessions()
        states = [connect_state(flow, keys=keys, tmux_state=tmux_state)
                  for flow in connect_flows()]
    raw = json.dumps(states, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def render_connect(flows=None):
    """Every card, its polling state, and transient page feedback.

    A connection notice reports the result of a completed action; it is not
    durable connection state. Return it separately so render_page() can put
    it in the same page-level banner as every other action result instead of
    making it look like content owned by one Connections card (issue #835).
    """
    flows = connect_flows() if flows is None else flows
    keys = read_keys()
    tmux_state = tmux_sessions()
    states = [connect_state(flow, keys=keys, tmux_state=tmux_state)
              for flow in flows]
    busy = "1" if connect_busy(states) else "0"
    if busy == "1":
        # The live feed watches the cards for as long as one is mid-flow.
        WATCHER.connect_active()
    cards = "".join(render_connect_card(s) for s in states)
    section = CONNECT_SECTION_TPL.format(
        cards='<ul class="tbl">' + cards + "</ul>", busy=busy,
        status_url=html.escape(BASE) + "/status",
        fp=connect_fingerprint(states))
    feedback = [(state["id"], state["notice"])
                for state in states if state.get("notice")]
    return section, feedback


def take_connect_feedback(feedback):
    """Join rendered connection notices and consume the matching entries.

    Consumption happens only when the notice is actually promoted to the
    banner. An unrelated explicit banner therefore does not silently discard
    this feedback. Compare the text before removing it so a newer completion
    for the same flow cannot be consumed by an older render.
    """
    for flow_id, notice in feedback:
        hit = _relogin_notices.get(flow_id)
        if hit and hit[1] == notice:
            _relogin_notices.pop(flow_id, None)
    return " ".join(notice for _, notice in feedback)


def render_sessions_section(subs=None, profiles=None):
    return SESSIONS_SECTION_TPL.format(
        action_base=html.escape(SESS_BASE),
        new_session_fields=render_new_session_fields(profiles),
        sessions=render_sessions(subs),
    )


def render_new_session_fields(profiles=None):
    """Both add-session forms, settings page and workspace, come from here so
    their layout cannot drift (that is why the template is shared). The
    profile picker is passed IN rather than read here: the settings page
    already reads the profiles for its own panel, and one page render must
    not scan the directory twice."""
    if profiles is None:
        profiles = read_profiles()
    return NEW_SESSION_FIELDS_TPL.format(
        action_base=html.escape(SESS_BASE),
        profiles=render_profile_options(profiles),
    )


def pane_state(name, live, stopped):
    """Which of the three panes a session gets — the ONE derivation, read
    by the tab bar and by render_pane alike, and stamped into the markup
    so SCRIPT never has to re-derive it.

    It answers "is the pane attachable", which is not the question the
    tab's coloured dot answers. A session whose AGENT crashed still has a
    live tmux session holding the post-mortem shell, so its dot says
    `died` while its pane is `live` (issue #516). The client used to infer
    the pane from the dot and so tore that shell out on the next live-feed
    refresh, replacing the one surface that says WHY the agent died with a
    "starting…" placeholder (CodeRabbit on PR #522)."""
    if name in live:
        return "live"
    return "stopped" if name in stopped else "starting"


def render_tabs(names, live, stopped, died, selected):
    """The workspace tab bar. File order, not sorted: sessions.json
    preserves insertion order, so a new session appears as the
    rightmost tab, like any terminal app. The dot-only .state span
    reuses the list styling (its ::before is the dot).

    Each tab carries a close (x) button posting to the same
    /sessions/delete route the settings page uses (no back= field, so
    it redirects to the workspace). The button is a SIBLING of the tab
    link, not a child: a <form> inside an <a> is invalid markup, and
    keeping them apart also stops the tab-select click delegation from
    swallowing the close click. Closing kills a live agent and the
    button sits a few pixels from the session name, so SCRIPT arms it
    on the first click and only submits on the second.

    The name gets its own span so a long one (a dispatched
    hook-<owner/repo>-<hex> runs to 150 characters, and names are never
    shortened to fit — issue #236) ellipsizes instead of pushing the
    other tabs out of the bar; title carries it in full."""
    items = []
    base = html.escape(SESS_BASE)
    home = html.escape(TERM_HOME)
    for name in names:
        safe = html.escape(name)
        cur = ' aria-current="page"' if name == selected else ""
        if name in live:
            # The pane is up either way; whether an AGENT is in it is what
            # the dot has to say (issue #516).
            state = "died" if name in died else "live"
        elif name in stopped:
            state = "stopped"
        else:
            state = "starting"
        # The dot is the only cue this bar has room for, so a died session
        # gets the words in the tooltip: the row on the settings page is the
        # other place that says it, and neither is where the operator is
        # looking when a session dies under them.
        tip = (safe + " &mdash; the agent died") if state == "died" else safe
        # The dot's state and the PANE's state are different questions, and
        # the dot carries both answers side by side: `died` says the agent
        # is gone, `live` says its tmux session is still attachable. SCRIPT
        # reads data-pane-state and never guesses the second from the first
        # (issue #516). It rides on this span rather than on the <a> so that
        # the tab's own attribute order stays as it was.
        ps = pane_state(name, live, stopped)
        items.append(
            # This id is the tab's morph key, not a styling hook. Without a
            # stable identity Idiomorph may reuse a deleted tab's focused
            # close button for the next sibling. ignoreActiveValue then
            # preserves that button's client-only "Close?" text while its
            # data-close/label move to another session (issue #579).
            f'<span class="tab-wrap" id="tab-wrap-{safe}">'
            f'<a class="tab" data-tab="{safe}" href="{home}?tab={safe}"{cur}'
            f' title="{tip}">'
            f'<span class="state" data-state="{state}"'
            f' data-pane-state="{ps}"></span>'
            f'<span class="tab-name">{safe}</span></a>'
            f'<form class="tab-close" method="post" action="{base}/sessions/delete">'
            f'<input type="hidden" name="name" value="{safe}">'
            f'<button type="submit" class="tab-x" data-close="{safe}" '
            f'aria-label="Close {safe}" title="Close {safe}">&times;</button>'
            f'</form></span>'
        )
    if not items:
        items.append('<span class="tab-empty">No sessions yet.</span>')
    return "".join(items)


def render_msg(message, page, kind="ok"):
    """The page-level feedback banner ("Session added", "Key saved"…),
    with a dismiss (x) that works both ways: it is a LINK back to
    `page` — the same page minus the ?ok= that produced the banner —
    so a scriptless browser dismisses it by re-rendering, while SCRIPT
    intercepts the click and only removes the element. That
    distinction matters on the workspace, where an actual navigation
    would tear down every attached terminal iframe.

    Dismissal is manual only (issue #246). The banner sits in normal
    flow, so its removal resizes the panes below it; a move the user
    asked for reads as a response, the same move on a timer reads as
    the page lurching on its own.

    `kind` ("ok" / "warn" / "error") picks the CSS palette via
    data-kind - a failure used to render in the same green as a
    success, indistinguishable at a glance (issue #549). An error
    also gets role="alert" (assertive) instead of role="status"
    (polite). Every kind gets a copy button, since the operator has
    no shell here to select the banner text from and may need to
    paste it elsewhere, whichever kind it is."""
    if not message:
        return ""
    role = "alert" if kind == "error" else "status"
    return (
        f'<div class="msg" data-kind="{kind}" role="{role}">'
        f'<span class="msg-text">{html.escape(message)}</span>'
        f'{copy_button("this message", value=message)}'
        f'<a class="msg-x" href="{html.escape(page, quote=True)}" '
        f'aria-label="Dismiss" title="Dismiss">&times;</a>'
        f'</div>'
    )


VIEWS = ("tabs", "grid")


def view_href(name, view):
    """A workspace URL: which tab is selected, and which layout it is in.

    `tabs` is spelled as the ABSENCE of the parameter rather than as
    `?view=tabs`, so every href the page already had (a tab, a Dismiss,
    the redirect after adding a session) keeps the exact shape it has
    always had and only the grid needs a parameter."""
    q = ("?tab=" + urllib.parse.quote(name, safe="")) if name else ""
    if view == "grid":
        q = (q + "&" if q else "?") + "view=grid"
    return TERM_HOME + q


def render_view_toggle(selected, view):
    """The tab bar's layout switch: four squares to spread every session
    out at once, one square to come back to a single terminal.

    A LINK, to the same page in the other layout, so the switch works
    with scripting off; SCRIPT intercepts the click and re-lays the panes
    in place, because following this href for real would tear down every
    attached terminal on the page and re-attach it a moment later.

    It keeps the selected tab in the href either way: leaving the grid
    has to land on some ONE session, and the one the operator last had up
    is the least surprising.

    BOTH icons are in the markup, and CSS shows the one the current layout
    is not (see .viewtog in settings.css). That is what lets SCRIPT flip
    the layout without rebuilding this control: it can rewrite an href and
    a label, but the other icon would have to be a second copy of an
    inline SVG that already lives in this file. Before this the button
    kept the icon and the `data-view-to` it was RENDERED with, so pressing
    it twice went to the grid and then stayed there - a control whose
    obvious use is in and straight back out."""
    grid = view == "grid"
    label = "Single pane" if grid else "Grid: every session at once"
    return (
        f'<a class="viewtog" data-view-to="{"tabs" if grid else "grid"}" '
        f'href="{html.escape(view_href(selected, "tabs" if grid else "grid"), quote=True)}" '
        f'title="{label}" aria-label="{label}">'
        f'<span class="i-grid">{ICON_GRID}</span>'
        f'<span class="i-single">{ICON_SINGLE}</span></a>'
    )


def render_pane(name, live, stopped):
    """One session's pane, and only a live one gets a terminal. The ttyd
    attach wrapper greets a not-yet-started session with an error and
    exits, so a starting session gets a placeholder instead (SCRIPT swaps
    in the iframe once the state flips; without JS, reloading does). A
    stopped session gets an honest placeholder: nothing is coming up
    until a start revives it.

    data-ph records which of the three states the pane was built for —
    on the iframe too, so SCRIPT can tell a terminal that is still wired
    to a live tmux session from one whose session has since gone (issue
    #241). It stays on the PANE and is not repeated on the cell around
    it, so a slice of the markup from data-ph to the next `</div>` is
    still this pane and nothing else."""
    safe = html.escape(name)
    state = pane_state(name, live, stopped)
    if state == "stopped":
        # The Start button lives HERE, not only in the settings page's session
        # row: this pane is what the operator is looking at when they find out
        # the session is down, and sending them to another page to press a
        # button that changes THIS pane is a detour with a reload at the end
        # of it. Same route the row posts to, and back=workspace, so it
        # returns to the workspace with this session's tab selected. Named
        # explicitly rather than left to SESS_PAGE's default: /<user>/ is a
        # workspace for EVERY user, while that default is the settings page
        # for anyone but the primary one (CodeRabbit on PR #452).
        return (f'<div class="pane placeholder" data-pane="{safe}" '
                f'data-ph="stopped">'
                f'<span class="ph-msg">{safe} is stopped &mdash; nothing '
                f'starts it on its own.</span>'
                f'<form class="inline" method="post" '
                f'action="{html.escape(SESS_BASE)}/sessions/restart">'
                f'<input type="hidden" name="name" value="{safe}">'
                f'<input type="hidden" name="back" value="workspace">'
                f'<button type="submit" class="btn small">Start</button>'
                f'</form></div>')
    if state == "starting":
        return (f'<div class="pane placeholder" data-pane="{safe}" '
                f'data-ph="starting">{safe} is starting&hellip; '
                f'reload in a few seconds.</div>')
    return (f'<iframe class="pane" data-pane="{safe}" data-ph="live" '
            f'src="{html.escape(session_url(name))}" title="{safe} terminal" '
            f'allow="clipboard-read; clipboard-write"></iframe>')


def render_cell(name, live, stopped, died, selected):
    """A pane and the caption that says whose it is.

    The caption is what the grid needs and the single-pane view does not
    (there the tab bar already says it, in the same place, one row up), so
    it is rendered either way and hidden by CSS in the tab layout: one
    cell shape for both, which is what lets the grid re-lay the panes that
    are already mounted instead of building a second set of its own.

    The caption is a LINK to this session's own tab, which is how a tile
    is opened full size: pressing the name of the thing you want to see
    more of needs no explaining, and it is the same href the tab carries,
    so it works with scripting off. `active` marks the selected session:
    which pane is showing in the tab layout, and which tile is outlined in
    the grid.

    The close (x) is the tab's own: in the grid the tab strip is hidden,
    so without one here a session could only be closed by leaving the
    layout that shows it. Same route, same class, so SCRIPT gives it the
    same two-click arming, and a SIBLING of the caption link rather than
    a child of it, for the reason render_tabs gives."""
    safe = html.escape(name)
    base = html.escape(SESS_BASE)
    if name in live:
        # The pane is up either way; whether an AGENT is in it is what the
        # dot has to say (issue #516).
        state = "died" if name in died else "live"
    elif name in stopped:
        state = "stopped"
    else:
        state = "starting"
    cur = " active" if name == selected else ""
    label = "Open " + safe + " full size"
    return (
        f'<div class="cell{cur}" data-cell="{safe}">'
        f'<a class="cell-head" data-open="{safe}" '
        f'href="{html.escape(view_href(name, "tabs"), quote=True)}" '
        f'title="{label}" aria-label="{label}">'
        f'<span class="state" data-state="{state}"></span>'
        f'<span class="cell-name">{safe}</span>'
        f'<span class="cell-open" aria-hidden="true">{ICON_EXPAND}</span>'
        f'</a>'
        f'<form class="cell-close" method="post" action="{base}/sessions/delete">'
        f'<input type="hidden" name="name" value="{safe}">'
        f'<button type="submit" class="tab-x" data-close="{safe}" '
        f'aria-label="Close {safe}" title="Close {safe}">&times;</button>'
        f'</form>'
        f'{render_pane(name, live, stopped)}'
        f'</div>'
    )


def render_panes(names, live, stopped, died, selected, view):
    """What the server puts in #panes.

    In the tab layout, only the SELECTED session: the others are mounted
    by SCRIPT as they are first shown, so a page load costs one terminal
    rather than one per session. The grid is the case where every session
    is on screen at once, so there the server renders them all and a
    scriptless browser gets the whole grid."""
    if not names:
        return '<div class="pane placeholder active">No session selected.</div>'
    if view == "grid":
        return "".join(
            render_cell(n, live, stopped, died, selected) for n in names)
    if selected is None:
        return '<div class="pane placeholder active">No session selected.</div>'
    return render_cell(selected, live, stopped, died, selected)


def render_head(title):
    """Page head, carrying the live feed's handle: where to stream from,
    and the fingerprint of the state this HTML was rendered from — so a
    change landing between render and stream-connect is not missed (the
    first frame simply disagrees with data-fp and triggers a refresh)."""
    return HEAD_TPL.format(
        title=title,
        events=html.escape(SESS_BASE + "/sessions/events"),
        sk=html.escape(BASE + "/sk", quote=True),
        oidc=html.escape(BASE + "/oidc", quote=True),
        fp=session_fingerprint(),
        favicon=html.escape(FAVICON, quote=True),
    )


# Partial page renders. Every action and every live-feed refresh used to
# fetch the WHOLE settings page and then keep one or two of its regions:
# saving one secret forked the webhook CLI once per session, the email CLI
# and the WhatsApp bridge, for a list it then threw away - one to several
# seconds per click, with nothing on screen to say a save was under way.
# A request that names the regions it will keep, in this header, gets a
# page with only those regions filled in; the rest render empty. The client
# applies exactly the regions it asked for, so an empty one never reaches the
# screen. No header (or no known name in it) is the full page, as before:
# the no-JS form flow and every other client see no difference.
SECTIONS_HEADER = "X-Agent-Box-Sections"
# Render metering: each costly stage of render_page() records how long it
# took on the request thread. _send_html() reports the list as a
# Server-Timing header (browser devtools show it) and logs one line when the
# whole render was slow, so the next slowdown names its cause.
SLOW_RENDER_SECONDS = 1.0


@contextlib.contextmanager
def render_stage(name):
    started = time.monotonic()
    try:
        yield
    finally:
        stages = getattr(_request_local, "timings", None)
        if stages is not None:
            stages.append((name, time.monotonic() - started))
PAGE_SECTIONS = frozenset((
    "msg-slot", "restart-banner", "secrets-list", "sessions-list",
    "profile-picker",
    "profiles-list", "webhook-endpoint", "webhooks-list", "connect-list",
))
_request_local = threading.local()
_FROM_REQUEST = object()


def _staged(name, func, *args):
    with render_stage(name):
        return func(*args)


def parse_sections(value):
    """The known region ids named in a SECTIONS_HEADER value, or None (the
    full page) when it names none."""
    wanted = frozenset(
        name for name in re.split(r"[\s,]+", value or "")
        if name in PAGE_SECTIONS)
    return wanted or None


def render_page(message="", kind="ok", prefer_connect_feedback=False,
                sections=_FROM_REQUEST):
    """Render settings, promoting any completed connection action to feedback.

    An explicit action message normally wins so an unrelated render cannot
    discard connection feedback. The sign-in-started acknowledgement is the
    exception: its URL remains in place while the connection poll runs, so the
    later completion result must replace it rather than stay hidden behind it.
    """
    if sections is _FROM_REQUEST:
        sections = getattr(_request_local, "sections", None)

    def want(*ids):
        return sections is None or not sections.isdisjoint(ids)

    connect_section, connect_feedback = "", []
    if want("connect-list"):
        flows = connect_flows()
        if flows:
            connect_section, connect_feedback = render_connect(flows)
    # Promoting a notice CONSUMES it, so only a response that carries the
    # banner may take it; a cards-only render leaves it for the next one.
    if connect_feedback and want("msg-slot") and (
            not message or prefer_connect_feedback):
        message = take_connect_feedback(connect_feedback)
        kind = "ok"
    restart_html = render_restart_banner(BASE + "/#maintenance")
    msg_html = render_msg(message, BASE + "/", kind)
    # One pass over the subscription state per render, feeding both
    # panels: it forks the pinned CLI once per session, so the Sessions
    # rows and the standing watches must not each pay for their own.
    # It is also the most expensive thing on the page, so a partial render
    # that keeps none of the panels it feeds skips it entirely.
    unavailable, subs, watches = "", None, []
    # The email listing is a fork of its own and the webhook panel renders
    # it last: start it now so it runs beside the per-session probes.
    if WEBHOOKS and want("webhooks-list") and os.path.isfile(EMAIL_CONFIG):
        PROBES.prefetch("email", email_list_files(), email_list_text)
    if want("sessions-list", "profiles-list", "webhook-endpoint",
            "webhooks-list"):
        unavailable = webhook_unavailable()
        if not unavailable and want("sessions-list", "profiles-list",
                                    "webhooks-list"):
            with render_stage("webhooks"):
                subs, watches = webhook_view()
    # One directory scan per render, feeding the picker in the Sessions row
    # and the panel below it — the same rule the subscription pass above
    # states, for the same reason.
    with render_stage("profiles-read"):
        profiles = read_profiles() if want(
            "sessions-list", "profile-picker", "profiles-list") else {}
    # Which of those profiles a standing watch is actually spending right
    # now (#582) - computed once here, from the same `watches` the webhooks
    # panel below already walks, so the profiles panel's delete warning and
    # that panel's per-row badge never disagree about what "in use" means.
    usage_unknown = watches is None
    usage = (profile_usage(watches)
             if want("profiles-list") and not usage_unknown else {})
    if unavailable:
        webhooks_section = WEBHOOK_UNAVAILABLE_TPL.format(text=unavailable)
    elif want("webhook-endpoint", "webhooks-list"):
        webhooks_section = WEBHOOKS_SECTION_TPL.format(
            endpoint=render_webhook_endpoint() if want("webhook-endpoint") else "",
            webhooks=render_webhooks(watches) if want("webhooks-list") else "")
    else:
        webhooks_section = ""
    return (
        render_head("Settings &mdash; " + html.escape(USER))
        + STYLE
        + BODY.format(
            user=html.escape(USER),
            base=html.escape(BASE),
            term_home=html.escape(TERM_HOME),
            mark=POTATO_SVG,
            keys=render_keys(read_keys()) if want("secrets-list") else "",
            # Every user, primary included: the HOME root page is the
            # terminal workspace, so session CRUD lives here.
            sessions_section=(
                _staged("sessions", render_sessions_section, subs, profiles)
                if want("sessions-list", "profile-picker") else ""),
            profiles_section=PROFILES_SECTION_TPL.format(
                base=html.escape(BASE),
                harnesses=render_harness_options(),
                effort=render_effort_options(),
                profiles=_staged(
                    "profiles", render_profiles, profiles, usage,
                    _staged("secrets", read_profile_secrets, profiles),
                    usage_unknown),
                modelhints=_staged("model-hints", render_model_hints, profiles),
                new_secrets=NEW_PROFILE_SECRETS if secrets_enabled() else "",
                kv_dialog=kv_dialog_html(html.escape(BASE)),
            ) if want("profiles-list") else "",
            webhooks_section=webhooks_section,
            sites_section=render_sites_section() if sections is None else "",
            connect_section=connect_section,
            message=msg_html,
            restart_banner=restart_html,
            password_section=(
                PASSWORD_SECTION.format(base=html.escape(BASE))
                if PASSWORD_CMD else ""
            ) + (render_passkey_section() if want("passkey-section") else "")
            + (render_sk_section() if want("sk-section") else ""),
            # Neither row is a region a partial render can keep, and each
            # asks systemd for its unit's state.
            domain_row=render_domain_row() if sections is None else "",
            update_row=(
                UPDATE_ROW.format(base=html.escape(BASE), update_line=render_update_line())
                if UPDATE_CMD and sections is None else ""
            ),
            reboot_row=(
                REBOOT_ROW.format(base=html.escape(BASE),
                                  reboot_line=render_reboot_line())
                if REBOOT_CMD and sections is None else ""
            ),
        )
        + SCRIPT
    )


SITES_SECTION_TPL = """<section aria-labelledby="sites-and-services">
    <h2 id="sites-and-services">Sites and services<a class="heading-anchor" href="#sites-and-services" aria-label="Copy link to Sites and services" title="Copy link to Sites and services"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M7.775 3.275a3.25 3.25 0 0 1 4.596 0l.354.354a3.25 3.25 0 0 1 0 4.596l-2.25 2.25a3.25 3.25 0 0 1-4.596 0 .75.75 0 0 1 1.06-1.06 1.75 1.75 0 0 0 2.475 0l2.25-2.25a1.75 1.75 0 0 0 0-2.475l-.354-.354a1.75 1.75 0 0 0-2.475 0L7.7 5.47a.75.75 0 1 1-1.06-1.06Zm.45 9.45a3.25 3.25 0 0 1-4.596 0l-.354-.354a3.25 3.25 0 0 1 0-4.596l2.25-2.25a3.25 3.25 0 0 1 4.596 0 .75.75 0 0 1-1.06 1.06 1.75 1.75 0 0 0-2.475 0l-2.25 2.25a1.75 1.75 0 0 0 0 2.475l.354.354a1.75 1.75 0 0 0 2.475 0L8.3 10.53a.75.75 0 1 1 1.06 1.06Z"/></svg></a></h2>
    <p class="note">Read-only view of <code>~/sites/*.caddy</code> preview snippets and your <code>systemd --user</code> services with current memory usage.</p>
    <div id="sites-list">{sites_list}</div>
    <div id="user-services-list">{services_list}</div>
  </section>"""


def parse_caddy_snippet(text):
    """Extract top-level site labels and reverse_proxy upstreams from a
    ~/sites/*.caddy snippet (issue #1131). Pure stdlib, best-effort.
    """
    sites = []
    upstreams = []
    seen_sites = set()
    seen_upstreams = set()
    depth = 0
    for raw in text.splitlines():
        line = re.sub(r"(?:^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        if depth == 0 and line.endswith("{"):
            header = line[:-1].strip()
            if header and not (header.startswith("(") and header.endswith(")")):
                for tok in re.split(r"[\s,]+", header):
                    if tok and tok not in seen_sites:
                        seen_sites.add(tok)
                        sites.append(tok)
        parts = line.split()
        if parts and parts[0] == "reverse_proxy":
            skip_next = False
            first_arg = True
            for tok in parts[1:]:
                if tok == "{":
                    break
                if skip_next:
                    skip_next = False
                    continue
                if tok.startswith("-"):
                    if tok in ("--from", "--to", "--header-up", "--header-down"):
                        skip_next = True
                    continue
                if first_arg and (tok.startswith("@") or tok.startswith("/") or tok == "*"):
                    first_arg = False
                    continue
                first_arg = False
                if tok not in seen_upstreams:
                    seen_upstreams.add(tok)
                    upstreams.append(tok)
        depth = max(0, depth + line.count("{") - line.count("}"))
    return sites, upstreams


def site_preview_href(label):
    """Return a safe http(s) URL for a Caddy site label, or None."""
    if not label or any(c in label for c in "*{} \t\r\n"):
        return None
    if label.startswith(("https://", "http://")):
        parsed = urllib.parse.urlsplit(label)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return label
        return None
    if SITE_HOST_RE.fullmatch(label):
        return "https://" + label
    return None


def read_sites_snippets():
    """List ~/sites/*.caddy snippets with their site addresses and upstreams."""
    if not SITES_DIR or not os.path.isdir(SITES_DIR):
        return []
    try:
        names = sorted(n for n in os.listdir(SITES_DIR) if n.endswith(".caddy"))
    except OSError:
        return []
    snippets = []
    for name in names:
        path = os.path.join(SITES_DIR, name)
        try:
            with open(path, "rb") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode):
                    continue
                raw = fh.read(SITES_SNIPPET_MAX_BYTES)
        except OSError:
            continue
        text = raw.decode("utf-8", errors="replace")
        sites, upstreams = parse_caddy_snippet(text)
        snippets.append({
            "file": name,
            "sites": sites,
            "upstreams": upstreams,
        })
    return snippets


def format_mem_bytes(value):
    """Format a systemd MemoryCurrent byte count for display."""
    if value is None or value < 0 or value >= UINT64_MAX:
        return "--"
    if value >= 1024 ** 3:
        return "%.2f GiB" % (value / (1024 ** 3))
    if value >= 1024 ** 2:
        return "%.1f MiB" % (value / (1024 ** 2))
    if value >= 1024:
        return "%.0f KiB" % (value / 1024)
    return "%d B" % value


def _user_bus_env():
    """Environment for talking to this Linux user's systemd --user bus,
    or None if no user bus socket is present.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or ("/run/user/%d" % os.getuid())
    bus_path = os.path.join(runtime_dir, "bus")
    if not os.path.exists(bus_path):
        return None
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + bus_path
    return env


def read_user_services():
    """Read this user's systemd --user service units and MemoryCurrent."""
    ctl = SYSTEMCTL or shutil.which("systemctl") or ""
    env = _user_bus_env()
    if not ctl or env is None:
        return []
    try:
        listed = subprocess.run(
            [ctl, "--user", "list-units", "--type=service", "--all",
             "--no-legend", "--no-pager", "--plain"],
            capture_output=True, text=True, env=env, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if listed.returncode != 0:
        return []
    base_state = {}
    unit_names = []
    for line in (listed.stdout or "").splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        unit, load, active, sub = parts[0], parts[1], parts[2], parts[3]
        if not unit.endswith(".service") or load == "not-found":
            continue
        if unit not in base_state:
            unit_names.append(unit)
            base_state[unit] = (active, sub)
    if not unit_names:
        return []
    props = {}
    try:
        shown = subprocess.run(
            [ctl, "--user", "show",
             "--property=Id,ActiveState,SubState,MemoryCurrent",
             "--", *unit_names],
            capture_output=True, text=True, env=env, timeout=5, check=False,
        )
        if shown.returncode == 0:
            for block in (shown.stdout or "").strip().split("\n\n"):
                cur = {}
                for row in block.splitlines():
                    k, sep, v = row.partition("=")
                    if sep:
                        cur[k] = v
                uid_name = cur.get("Id", "")
                if uid_name:
                    props[uid_name] = cur
    except (OSError, subprocess.TimeoutExpired):
        pass
    services = []
    for unit in unit_names:
        cur = props.get(unit, {})
        fallback_active, fallback_sub = base_state[unit]
        active = cur.get("ActiveState") or fallback_active
        sub = cur.get("SubState") or fallback_sub
        raw_mem = cur.get("MemoryCurrent", "")
        mem_bytes = None
        if raw_mem.isdigit():
            val = int(raw_mem)
            if 0 <= val < UINT64_MAX:
                mem_bytes = val
        services.append({
            "unit": unit,
            "active": active,
            "sub": sub,
            "memory_bytes": mem_bytes,
            "memory_human": format_mem_bytes(mem_bytes),
        })
    services.sort(key=lambda s: (
        0 if s["active"] == "active" else 1,
        -(s["memory_bytes"] if s["memory_bytes"] is not None else -1),
        s["unit"],
    ))
    return services[:USER_SERVICES_LIMIT]


def render_sites_section():
    """Render the read-only ~/sites/*.caddy and systemd --user services card."""
    snippets = read_sites_snippets()
    site_rows = []
    for item in snippets:
        fname = html.escape(item["file"])
        site_parts = []
        for label in item["sites"]:
            href = site_preview_href(label)
            safe_label = html.escape(label)
            if href:
                site_parts.append(
                    f'<a href="{html.escape(href, quote=True)}" '
                    f'target="_blank" rel="noopener noreferrer">{safe_label}</a>'
                )
            else:
                site_parts.append(f"<code>{safe_label}</code>")
        sites_html = ", ".join(site_parts) if site_parts else '<span class="note">no site block</span>'
        if item["upstreams"]:
            up_html = " &rarr; " + ", ".join(
                f"<code>{html.escape(u)}</code>" for u in item["upstreams"]
            )
        else:
            up_html = ""
        site_rows.append(
            f'<li><span class="nm"><code>{fname}</code>'
            f'<span class="note">{sites_html}{up_html}</span></span></li>'
        )
    sites_body = (
        "".join(site_rows)
        if site_rows else '<li class="empty">No ~/sites/*.caddy snippets.</li>'
    )
    sites_list = '<ul class="tbl"><li class="tbl-head">Sites (~/sites/*.caddy)</li>' + sites_body + "</ul>"

    services = read_user_services()
    svc_rows = []
    for svc in services:
        unit = html.escape(svc["unit"])
        state = html.escape(
            f'{svc["active"]} ({svc["sub"]})' if svc["sub"] else svc["active"]
        )
        mem = html.escape(svc["memory_human"])
        svc_rows.append(
            f'<li><span class="nm"><code>{unit}</code>'
            f'<span class="note">{state}</span></span>'
            f'<span class="note">{mem}</span></li>'
        )
    svc_body = (
        "".join(svc_rows)
        if svc_rows else '<li class="empty">No systemd --user services found.</li>'
    )
    services_list = (
        '<ul class="tbl"><li class="tbl-head"><span>User services (systemd --user)</span>'
        '<span>Memory</span></li>' + svc_body + "</ul>"
    )
    return SITES_SECTION_TPL.format(
        sites_list=sites_list,
        services_list=services_list,
    )


def render_users():
    """The vhost root on a box with more than one terminal user: which of
    them to open. Every user has their own auth on their own path, so this
    is a list of links and nothing more — it grants no access, and it says
    which user this browser is already authenticated as.

    Only the root daemon renders it, so reaching it means holding THAT
    user's password; everyone else bookmarks their own /<user>/ (which is
    the page this one links to) and never sees this list.
    """
    items = []
    for name in WEB_USERS:
        safe = html.escape(name)
        href = "/" + urllib.parse.quote(name, safe="") + "/"
        mine = " (you)" if name == USER else ""
        items.append(
            f'<li class="conn-row"><div class="conn-head">'
            f'<strong><a href="{href}">{safe}</a></strong>{mine}</div></li>'
        )
    return (
        render_head("Agent Box")
        + STYLE
        + '<main class="wrap"><section class="card"><div class="card-head">'
        + "<h2>Choose a user</h2></div>"
        + '<p class="note">Each user has their own terminal, sessions and '
        + "settings, behind their own sign-in.</p>"
        + '<ul class="tbl">' + "".join(items) + "</ul></section></main>"
    )


def render_home(message="", selected=None, kind="ok", view="tabs"):
    entries = {n: v for n, v in read_sessions().items() if SESSION_RE.match(n)}
    names = list(entries)
    stopped = {n for n, v in entries.items() if v.get("stopped")}
    # Stopped sessions are kept for their transcripts (issue #1163), not for
    # the tab bar or the grid: they appear on the Sessions panel's inactive
    # fold. One that was asked for by name still gets its tab and pane.
    names = [n for n in names if n not in stopped or n == selected]
    if selected not in entries:
        selected = "main" if "main" in entries else (names[0] if names else None)
    live = live_sessions()
    died = {n for n, v in entries.items() if crashed_status(v) is not None}
    # Dismissing keeps the selected tab and the layout it was dismissed in
    # (SESSION_RE names are URL-safe, so nothing here is escaped away).
    restart_html = render_restart_banner(BASE + "/#maintenance")
    msg_html = render_msg(message, view_href(selected, view), kind)
    return (
        render_head("Agent Box &mdash; " + html.escape(USER))
        + STYLE
        + HOME_BODY.format(
            base=html.escape(BASE),
            action_base=html.escape(SESS_BASE),
            term_base=html.escape(TERM_HOME),
            view=view,
            tabs=render_tabs(names, live, stopped, died, selected),
            view_toggle=render_view_toggle(selected, view),
            panes=render_panes(names, live, stopped, died, selected, view),
            new_session_fields=render_new_session_fields(),
            message=msg_html,
            restart_banner=restart_html,
            icon_info=ICON_INFO,
            icon_gear=ICON_GEAR,
            icon_chat=ICON_CHAT,
        )
        + SCRIPT
    )


def portal_b64url(text):
    """Decode one base64url JWS segment. Rejects anything non-canonical."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text or ""):
        raise ValueError("segment is not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def portal_jwks_fetch():
    """GET the portal's key set. Returns its parsed form, or None.

    HTTPS only, and the URL comes from box configuration — see
    PORTAL_JWKS_URL. Nothing in the token influences where this goes.
    urllib follows a redirect without restricting its scheme, so a
    response is rejected if it lands anywhere but https:// — otherwise a
    single compromised or misconfigured hop on an otherwise-HTTPS URL
    could downgrade every fetch to plaintext.
    """
    if not PORTAL_JWKS_URL.startswith("https://"):
        return None
    request = urllib.request.Request(
        PORTAL_JWKS_URL, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if not response.geturl().startswith("https://"):
                return None
            raw = response.read(JWKS_MAX_BYTES + 1)
    except Exception:
        # Any failure — DNS, TLS, timeout, 500 — is "no keys right now".
        # portal_jwks_keys falls back to the cached set, and a handover
        # fails closed if there is none.
        return None
    if len(raw) > JWKS_MAX_BYTES:
        return None
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(document, dict) or not isinstance(
            document.get("keys"), list):
        return None
    return document


def portal_jwks_cache_path():
    return os.path.join(portal_dir("jwks"), "cache.json")


def portal_jwks_read_cache():
    try:
        with open(portal_jwks_cache_path()) as handle:
            cached = json.load(handle)
        return cached if isinstance(cached, dict) else None
    except (OSError, ValueError):
        return None


def portal_jwks_write_cache(record):
    path = portal_jwks_cache_path()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".jwks.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle)
        os.replace(tmp, path)
    except OSError as exc:
        sys.stderr.write("portal: jwks cache write: %s\n" % exc)
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return record


def portal_jwks_keys(kid, force=False):
    """The portal's keys, from cache when it is fresh enough.

    Cached on disk, not in memory: this daemon is socket-activated and can be
    restarted under it, and a per-process cache would mean a fetch on every
    restart — on the one route an anonymous caller can reach.

    `force` is for the second attempt after a `kid` misses: a key the portal
    has just published is the ordinary reason for a miss, and refusing to
    look would make every rotation an outage.

    Either path — an expired cache or a forced retry — reaches
    portal_jwks_fetch(), so both are rate-limited by the same
    JWKS_REFETCH_FLOOR against `attempted`, the time of the last attempt
    WHETHER OR NOT it succeeded. Gating only the forced path left the
    ordinary post-TTL refresh unlimited: a portal that is down (or just
    slow, at a 10s timeout) turns every handover request arriving after
    the cache goes stale into a fresh outbound fetch, which is the same
    lever on the portal this floor exists to deny.
    """
    # The lock is held across the fetch: a concurrent request waits for the
    # refresh in flight, then re-reads the cache and uses what it produced,
    # instead of answering 401 or starting a second fetch. A failed attempt
    # moves `attempted`, so a persistent outage costs one bounded wait per
    # JWKS_REFETCH_FLOOR and every other request returns at once.
    with portal_jwks_lock():
        now = int(time.time())
        cached = portal_jwks_read_cache() or {}
        fetched, attempted, keys = portal_jwks_unpack(cached)
        # Every return below passes through this bound: a key set older
        # than JWKS_MAX_STALE is no key set, however the refresh went.
        usable = keys if now - fetched < JWKS_MAX_STALE else []
        fresh = usable and now - fetched < JWKS_TTL
        if fresh and not force:
            return usable
        if now - attempted < JWKS_REFETCH_FLOOR:
            # An attempt happened too recently to try again, whether that
            # was the ordinary refresh or a forced retry. Answer from what
            # we have rather than making either path a lever on the portal.
            return usable
        document = portal_jwks_fetch()
        after = int(time.time())
        if document is None:
            # Fetch failed. Stale keys still beat none, but only until
            # JWKS_MAX_STALE, measured again AFTER the fetch: it can take
            # seconds, and must not carry an expiring set past the bound.
            portal_jwks_write_cache(
                {"fetched": fetched, "attempted": after, "keys": keys})
            return keys if after - fetched < JWKS_MAX_STALE else []
        return portal_jwks_write_cache(
            {"fetched": after, "attempted": after,
             "keys": document.get("keys", [])})["keys"]


def portal_jwks_unpack(cached):
    """(fetched, attempted, keys) from a cache record, tolerating junk."""
    def seconds(name):
        try:
            return int(cached.get(name, 0))
        except (TypeError, ValueError):
            return 0
    keys = cached.get("keys") or []
    return seconds("fetched"), seconds("attempted"), (
        keys if isinstance(keys, list) else [])


@contextlib.contextmanager
def portal_jwks_lock():
    """Serialize cache read-decide-reserve across threads and processes."""
    with _PORTAL_JWKS_THREAD_LOCK:
        fd = os.open(portal_jwks_cache_path() + ".lock",
                     os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


_PORTAL_JWKS_THREAD_LOCK = threading.Lock()


# SubjectPublicKeyInfo prefix for an Ed25519 key: SEQUENCE { SEQUENCE {
# OID 1.3.101.112 }, BIT STRING }. Fixed, because the key length is, so
# building the DER is a concatenation and not an encoder — no crypto here.
ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


def portal_jwk_to_pem(jwk):
    """PEM for an Ed25519 JWK, or None if this is not one.

    Only OKP/Ed25519, which is what the handover contract requires
    (docs/portal-handoff.md). Another key type is skipped rather than
    guessed at: verifying with the wrong curve is not a thing to improvise.
    """
    if not isinstance(jwk, dict):
        return None
    if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
        return None
    # A key published for encryption must not be accepted for signatures.
    if jwk.get("use") not in (None, "sig"):
        return None
    try:
        raw = portal_b64url(jwk.get("x") or "")
    except ValueError:
        return None
    if len(raw) != 32:
        return None
    body = base64.b64encode(ED25519_SPKI_PREFIX + raw).decode("ascii")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return ("-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines)
            + "\n-----END PUBLIC KEY-----\n")


def portal_signature_ok(signing_input, signature, kid=""):
    """True if any of the portal's published keys signs signing_input.

    Keys come from the portal's JWKS (see portal_jwks_keys), so a rotation
    is the portal's business alone and no box has to be redeployed for one.
    On a `kid` the cache does not know, this refetches ONCE — a key just
    published is the ordinary reason for a miss.

    Ed25519 through openssl, not a python JWT library: this daemon takes no
    third-party import (see the module header), and hand-rolling curve
    arithmetic here would be a far worse trade than one subprocess on a
    route that runs about once a user per day. openssl reads both operands
    from files — `-rawin` streams the message rather than a digest of it,
    which is what EdDSA signs.
    """
    if len(signature) != 64:
        # Ed25519 is fixed-width. Reject early so a malformed token cannot
        # reach openssl at all.
        return False
    keys = portal_jwks_keys(kid)
    pems = portal_jwks_pems(keys, kid)
    if not pems and kid:
        # The `kid` matched nothing we hold. Refetch once (rate-limited)
        # and look again, so a rotation is not an outage.
        pems = portal_jwks_pems(portal_jwks_keys(kid, force=True), kid)
    if not pems:
        return False
    # NOT the default /tmp. This unit runs ProtectSystem=strict with no
    # PrivateTmp, so its whole filesystem is read-only apart from
    # ReadWritePaths — /tmp included, and a TemporaryDirectory there raises
    # before any of the handling below, which would answer a handover 500 on
    # every real box. The agent unit HAS PrivateTmp and this one does not,
    # which is exactly why a dev rig never sees it. WEB_SESSION_DIR is under
    # the user's home, which is writable by construction.
    with tempfile.TemporaryDirectory(
            prefix="verify.", dir=portal_dir("verify")) as work:
        msg = os.path.join(work, "msg")
        sig = os.path.join(work, "sig")
        with open(msg, "wb") as handle:
            handle.write(signing_input)
        with open(sig, "wb") as handle:
            handle.write(signature)
        key_path = os.path.join(work, "key.pem")
        for pem in pems:
            with open(key_path, "w") as handle:
                handle.write(pem)
            try:
                done = subprocess.run(
                    [OPENSSL, "pkeyutl", "-verify", "-pubin",
                     "-inkey", key_path,
                     "-rawin", "-in", msg, "-sigfile", sig],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, check=False)
            except (OSError, subprocess.SubprocessError):
                # A key openssl will not load is a bad entry in the key set,
                # not a verdict on the token: try the rest rather than
                # admitting or refusing on the strength of one.
                continue
            if done.returncode == 0:
                return True
    return False


def portal_jwks_pems(keys, kid=""):
    """The candidate PEMs from a key set, most specific first.

    A token carrying a `kid` narrows to that key. Without one — `kid` is
    advisory in the contract — every Ed25519 key in the set is tried, which
    is what makes a rotation transparent to the portal.
    """
    if kid:
        keys = [k for k in keys
                if isinstance(k, dict) and k.get("kid") == kid]
    pems = [portal_jwk_to_pem(k) for k in keys]
    return [pem for pem in pems if pem]


def portal_claims(token, expected_aud="agent-box"):
    """Verify a portal-signed token and return its claims, or raise
    ValueError.

    `expected_aud` separates what this signature is FOR: a handover token
    (the default, "agent-box") authorizes establishing a session for the
    `sub` it names, where a portal-user-transfer token (see
    portal_admin_claims) authorizes changing WHICH portal user this linux
    user answers to. Both are signed with the same key, so the audience is
    the only thing stopping one from being replayed as the other.

    The message is deliberately coarse. A caller on this route is
    unauthenticated, so telling it WHICH check failed would let it tune a
    token against the box one field at a time.
    """
    parts = (token or "").split(".")
    if len(parts) != 3:
        raise ValueError("malformed token")
    try:
        header = json.loads(portal_b64url(parts[0]))
        payload = json.loads(portal_b64url(parts[1]))
        signature = portal_b64url(parts[2])
    except (ValueError, UnicodeDecodeError):
        raise ValueError("malformed token")
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise ValueError("malformed token")
    # Fixed single algorithm, compared before anything else is read. The
    # header does not SELECT a verifier here — there is only one — so the
    # substitution that "alg" confusion depends on has nothing to choose.
    if header.get("alg") != "EdDSA":
        raise ValueError("unsupported algorithm")
    kid = header.get("kid")
    if not isinstance(kid, str) or len(kid) > 256:
        # Advisory, and bounded: it selects among keys the PORTAL published,
        # so a hostile value can only fail to match. Anything unusable is
        # treated as absent, which falls back to trying every key.
        kid = ""
    if not portal_signature_ok(
            (parts[0] + "." + parts[1]).encode("ascii"), signature, kid):
        raise ValueError("bad signature")
    # Only now are the claims worth reading: everything below is content
    # the portal signed.
    if payload.get("iss") != PORTAL_ISSUER:
        raise ValueError("wrong issuer")
    aud = payload.get("aud")
    if isinstance(aud, list):
        aud = aud[0] if len(aud) == 1 else None
    if aud != expected_aud:
        # A constant audience, not this box's hostname — the token is scoped
        # to a user and a project, not to a box (#541). What it separates is
        # a HANDOVER token from every other token the portal signs with the
        # same key, so a portal API token replayed here fails.
        raise ValueError("wrong audience")
    now = int(time.time())
    try:
        iat = int(payload["iat"])
        exp = int(payload["exp"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("missing or malformed iat/exp")
    if iat > now + TOKEN_LEEWAY:
        raise ValueError("issued in the future")
    if exp <= now - TOKEN_LEEWAY:
        raise ValueError("expired")
    if exp - iat > TOKEN_MAX_TTL:
        # A long-lived handover token is a bearer credential for the box.
        # The ceiling is the box's, so a portal bug cannot mint one.
        raise ValueError("lifetime over the ceiling")
    for name in ("sub", "jti"):
        value = payload.get(name)
        if not isinstance(value, str) or not 1 <= len(value) <= 256:
            raise ValueError("missing or malformed " + name)
    # `project` is OPTIONAL: the MVP portal mints tokens without one, and
    # the route's URL already names the linux user being addressed, so the
    # claims never have to SELECT one (see _portal_handoff). A box that DOES
    # declare a project still demands a matching claim — the check is there,
    # not here, because whether it applies is this box's configuration and
    # not a property of the token.
    project = payload.get("project")
    if project is not None and (
            not isinstance(project, str) or not 1 <= len(project) <= 256):
        raise ValueError("malformed project")
    return payload


def portal_dir(kind):
    """One of the handover state directories, created 0700 on demand."""
    path = os.path.join(WEB_SESSION_DIR, kind)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def portal_record_path(kind, value):
    """Where a record for `value` lives.

    Named by the SHA-256 of the secret, never the secret: the store then
    cannot be read back into a live cookie, and no caller-supplied string
    ever reaches a path component.
    """
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return os.path.join(portal_dir(kind), digest + ".json")


def portal_spend_jti(jti, exp, kind="spent"):
    """Record a token id as spent. False if it was already spent.

    O_EXCL is the whole mechanism: two concurrent posts of one token race
    on the same create, and exactly one of them wins.

    The record outlives `exp` by TOKEN_LEEWAY, because the token does:
    portal_claims accepts one until `exp + TOKEN_LEEWAY` to allow for clock
    skew. A record pruned at `exp` would leave that window with the id no
    longer spent, and the same token could mint a SECOND session — the one
    thing single-use exists to stop.
    """
    path = portal_record_path(kind, jti)
    # Write the whole marker to a private temp file, then link() it into
    # place: link fails if the name exists, so a marker is never visible
    # half-written (a prune could have judged an empty one and dropped it,
    # reopening a replay) and an existing marker is never replaced.
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".spent.")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump({"expires": exp + TOKEN_LEEWAY}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    except OSError:
        # FileExistsError (spent before) and a write failure both refuse.
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return True


def portal_prune(now=None):
    """Drop expired sessions and spent token ids.

    Called on the handover route (rare) rather than on verify (every
    request that carries a session cookie): expiry is enforced per record
    when it is read, so this only bounds the directory.
    """
    now = int(time.time()) if now is None else now
    for kind in ("sessions", "spent", "transfer-spent", "passkey-spent"):
        try:
            names = os.listdir(portal_dir(kind))
        except OSError:
            continue
        for name in names:
            path = os.path.join(portal_dir(kind), name)
            try:
                with open(path) as handle:
                    expires = int(json.load(handle).get("expires", 0))
            except (OSError, ValueError, TypeError, AttributeError):
                # An unreadable record is not a valid session either. Drop
                # it rather than leaving something no reader can judge --
                # unless it is young: a writer may still be filling it (a
                # spent-marker is created before its JSON, a session is a
                # dot-prefixed temp file until os.replace), and removing it
                # now would break that sign-in or reopen a replay.
                try:
                    if now - os.stat(path).st_mtime < 300:
                        continue
                except OSError:
                    continue
                expires = 0
            if expires <= now:
                with contextlib.suppress(OSError):
                    os.unlink(path)


def portal_write_json_atomic(path, record, prefix):
    """Write `record` to `path` 0600: a reader sees the whole old document
    or the whole new one, and both file and directory are fsynced."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=prefix)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dfd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def portal_session_new(claims):
    """Mint a box session for verified claims and return its cookie value."""
    value = secrets.token_urlsafe(32)
    now = int(time.time())
    record = {
        "sub": claims.get("sub", ""),
        "project": claims.get("project", ""),
        "issuer": claims.get("iss", ""),
        "jti": claims.get("jti", ""),
        "created": now,
        "expires": now + SESSION_TTL,
    }
    path = portal_record_path("sessions", value)
    portal_write_json_atomic(path, record, ".session.")
    return value


def portal_session_ok(value):
    """True if `value` names a live session. Expiry is decided HERE.

    The browser's Max-Age is a hint it is free to ignore; this record is
    what a session actually is, so a cookie that outlives it is refused.

    Also decided here (issue #774): a session is only live for the portal
    user this box CURRENTLY answers to. A completed transfer's
    portal_revoke_sessions already deletes the old identity's records up
    front, but a handoff racing that same transfer could mint one in the
    narrow window between that scan and the new mapping being published --
    this per-use check is what catches that one too, rather than relying
    on the one-time scan alone.
    """
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value):
        return False
    try:
        with open(portal_record_path("sessions", value)) as handle:
            record = json.load(handle)
        expires = int(record.get("expires", 0))
        sub = record.get("sub")
        kind = record.get("kind")
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    if kind == "passkey":
        # A passkey session (issue #999) lives only while its passkey does
        # and only in the epoch it was minted in: removing the passkey, a
        # password change or a portal transfer ends it, whatever the cookie
        # says. An unreadable store denies WITHOUT deleting the record, so
        # a temporary read error does not sign the user out for good.
        try:
            doc = passkey_load(strict=True)
        except PasskeyError:
            return False
        if (expires > int(time.time()) and record.get("epoch", 0) == doc["epoch"]
                and passkey_find(doc, str(record.get("credential") or ""))):
            return True
        with contextlib.suppress(OSError):
            os.unlink(portal_record_path("sessions", value))
        return False
    if not portal_handoff_enabled():
        return False
    if expires <= int(time.time()) or sub != portal_user_current():
        with contextlib.suppress(OSError):
            os.unlink(portal_record_path("sessions", value))
        return False
    return True


def portal_cookie_name():
    return "__Host-agent_box_session_" + os.environ.get(
        "AGENT_BOX_SETTINGS_USER", "agent")


def portal_cookie_value(header):
    """Pull this box's session cookie out of a Cookie header."""
    name = portal_cookie_name()
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


# Adding a passkey is a permanent way in, so a session (a portal handover or
# a passkey sign-in) may add one only while it is this young: a stolen cookie
# is not enough once its owner signed in more than this long ago. A password
# login is held to the same bar differently: caddy demands the password again
# on the add routes (see the settings handle in the Caddyfile).
PASSKEY_ADD_FRESH = 600


def portal_session_fresh(value):
    """True if `value` names a live session minted within PASSKEY_ADD_FRESH."""
    if not portal_session_ok(value):
        return False
    try:
        with open(portal_record_path("sessions", value)) as handle:
            created = int(json.load(handle).get("created", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return 0 <= int(time.time()) - created <= PASSKEY_ADD_FRESH


# --- Passkey sign-in (issue #999) -----------------------------------------
# A passkey is a second way in, never the only one: the box password still
# works everywhere and is the recovery path. A passkey sign-in mints the SAME
# host-only __Host-agent_box_session_<user> cookie a portal handover does, so
# every forward_auth branch caddy already has (settings, downloads, the
# workspace, the terminal WebSocket) admits it with no route of its own; the
# record says which kind it is, and _portal_verify judges each by its own
# rules.
#
# Verification is done here, with openssl for the one signature check, and no
# third-party WebAuthn library: this daemon takes no third-party import (see
# the module header), the same reason portal_signature_ok shells out. The
# ceremony is deliberately the narrow one -- ES256 only, attestation "none",
# user verification REQUIRED -- so what is checked is short enough to read:
#
#   clientDataJSON  type, a challenge this daemon issued (HMAC, unexpired,
#                   single-use), origin == https://<rp_id>, not crossOrigin
#   authenticatorData  rpIdHash == sha256(rp_id), UP and UV flags set, and a
#                   sign count that never goes backwards once it is non-zero
#   signature       ECDSA P-256 over authenticatorData || sha256(clientData)
#
# The RP ID is the host name the passkey was ENROLLED on, proven at enrollment
# (the browser's own origin and rpIdHash have to match it) and stored with the
# credential; sign-in checks against that stored value, never against the
# request's Host header. An IP-literal host cannot have passkeys (WebAuthn
# forbids it), and a passkey enrolled on one name does not work on another.
PASSKEY_SESSION_TTL = 30 * 86400   # like the password cookie's Max-Age
PASSKEY_CHALLENGE_TTL = 300
PASSKEY_MAX = 20
PASSKEY_BODY_MAX = 16 * 1024
PASSKEY_ES256 = -7
PASSKEY_P256_SPKI = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d030107034200")
PASSKEY_LABEL_RE = re.compile(r"[^\x00-\x1f\x7f]{1,64}")
PASSKEY_HOST_RE = re.compile(
    r"(?=.{1,253}\Z)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")
_PASSKEY_THREAD_LOCK = threading.Lock()


class PasskeyError(ValueError):
    """A passkey ceremony was refused. The message is for the operator's
    journal; an unauthenticated caller only ever gets one generic answer."""


class PasskeyUnavailable(PasskeyError):
    """The passkey store or a session file could not be read or written.
    Unlike a refusal this is not a verdict on the caller, so a handler
    answers 503 (retry) rather than 401 or 400."""


def passkey_b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def passkey_unb64u(text, limit=8192):
    if not isinstance(text, str) or len(text) > limit or \
            not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise PasskeyError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):      # binascii.Error is a ValueError
        raise PasskeyError("not base64url")


def passkey_rp_id(host):
    """The relying-party id for a request's Host header, or "" when the host
    cannot carry passkeys (an IP literal, or not a plain DNS name)."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        return ""
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if not PASSKEY_HOST_RE.fullmatch(host) or \
            re.fullmatch(r"[0-9.]+", host):
        return ""
    return host


def passkey_origin_ok(origin, rp_id):
    if origin == "https://" + rp_id:
        return True
    # A browser treats http://localhost as a secure context and lets it use
    # WebAuthn; allowing it keeps a local rig and the tests honest. No box
    # is served as "localhost", and the rp_id is bound at enrollment.
    return rp_id == "localhost" and bool(
        re.fullmatch(r"http://localhost(:[0-9]{1,5})?", origin or ""))


def passkey_store_path():
    return os.path.join(WEB_SESSION_DIR, "passkeys.json")


@contextlib.contextmanager
def passkey_lock():
    """Serialize a read-modify-write of the passkey store (threads in this
    daemon, and a second daemon process during a restart)."""
    with _PASSKEY_THREAD_LOCK:
        # Only the SETUP is translated: an error raised by the caller's body
        # must reach the caller unchanged.
        try:
            os.makedirs(WEB_SESSION_DIR, mode=0o700, exist_ok=True)
            lock = open(passkey_store_path() + ".lock", "a")
        except OSError as exc:
            sys.stderr.write("agent-box-settings: passkey lock unavailable: %s\n" % exc)
            raise PasskeyUnavailable("the passkey store is busy; try again")
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError as exc:
                sys.stderr.write("agent-box-settings: passkey lock failed: %s\n" % exc)
                raise PasskeyUnavailable("the passkey store is busy; try again")
            yield


def passkey_cred_ok(cred):
    return (isinstance(cred, dict)
            and all(isinstance(cred.get(k), str) for k in ("id", "spki", "rp_id", "label"))
            and isinstance(cred.get("sign_count", 0), int)
            and not isinstance(cred.get("sign_count", 0), bool))


def passkey_load(strict=False):
    """{"user": handle, "credentials": [...], "epoch": n}; empty when there
    is no store. `epoch` counts the events that end every passkey session at
    once (a password change, a portal transfer): a session record carries the
    epoch it was minted in and is live only while it is still current.

    A READER (strict=False) treats an unreadable or malformed store as empty,
    which fails CLOSED: no passkey can sign in, and the password still works.
    Anything that decides on, or WRITES, the store passes strict=True: a store
    that cannot be read, or whose shape is wrong, raises PasskeyUnavailable
    instead of being read as empty or silently filtered, because writing that
    back would destroy the passkeys in it."""
    empty = {"user": "", "credentials": [], "epoch": 0}
    if not WEB_SESSION_DIR:
        return empty

    def bad(why):
        sys.stderr.write("agent-box-settings: passkey store unreadable (%s)\n" % why)
        if strict:
            raise PasskeyUnavailable("the passkey store is unreadable; try again")
        return empty
    try:
        with open(passkey_store_path()) as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return empty
    except (OSError, ValueError, RecursionError):
        return bad("read")
    if not isinstance(doc, dict):
        return bad("not an object")
    creds = doc.get("credentials", [])
    user = doc.get("user", "")
    epoch = doc.get("epoch", 0)
    if (not isinstance(creds, list) or not isinstance(user, str)
            or not isinstance(epoch, int) or isinstance(epoch, bool)):
        return bad("wrong shape")
    if not all(passkey_cred_ok(c) for c in creds):
        if strict:
            return bad("malformed credential")
        creds = [c for c in creds if passkey_cred_ok(c)]
    return {"user": user, "credentials": creds, "epoch": epoch}


def passkey_save(doc):
    try:
        os.makedirs(WEB_SESSION_DIR, mode=0o700, exist_ok=True)
        portal_write_json_atomic(passkey_store_path(), doc, ".passkeys.")
    except OSError as exc:
        sys.stderr.write("agent-box-settings: passkey store write failed: %s\n" % exc)
        raise PasskeyUnavailable("could not save the passkey store; try again")


def passkey_find(doc, credential_id):
    for cred in doc["credentials"]:
        if hmac.compare_digest(cred["id"], credential_id):
            return cred
    return None


def passkey_enabled():
    """Whether the unauthenticated sign-in routes answer at all: only once a
    passkey exists, so a box with none exposes nothing new."""
    return bool(WEB_SESSION_DIR and passkey_load()["credentials"])


def passkey_hmac_key():
    """The per-user key challenges are signed with, created on first use.
    The key is written to a private temp file and link()ed into place, so
    the final name never holds a partial key (a failed first write cannot
    wedge enrollment) and two first uses racing both end up reading the
    winner's."""
    path = os.path.join(portal_dir("passkey"), "challenge.key")
    for _ in range(3):
        try:
            with open(path, "rb") as handle:
                key = handle.read()
            if len(key) == 32:
                return key
            # A short file is not ours to trust: replace it below.
            with contextlib.suppress(OSError):
                os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            raise PasskeyUnavailable("cannot read the challenge key")
        try:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".key.")
        except OSError:
            raise PasskeyUnavailable("cannot write the challenge key")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(32))
                handle.flush()
                os.fsync(handle.fileno())
            os.link(tmp, path)
        except FileExistsError:
            continue
        except OSError:
            raise PasskeyUnavailable("cannot write the challenge key")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    raise PasskeyUnavailable("cannot read the challenge key")


def passkey_challenge_new(purpose):
    """A stateless challenge: 16 random bytes, an expiry and an HMAC over
    both and the purpose. Issuing one writes nothing to disk, so the
    unauthenticated options route cannot be used to fill it."""
    body = secrets.token_bytes(16) + (
        int(time.time()) + PASSKEY_CHALLENGE_TTL).to_bytes(8, "big")
    mac = hmac.new(passkey_hmac_key(), purpose.encode() + b"\0" + body,
                   hashlib.sha256).digest()[:16]
    return passkey_b64u(body + mac)


def passkey_challenge_check(challenge, purpose):
    """The raw challenge if this daemon issued it for `purpose` and it has
    not expired; spending it is a separate step, done only after the
    signature verified (see passkey_challenge_spend)."""
    raw = passkey_unb64u(challenge, limit=128)
    if len(raw) != 40:
        raise PasskeyError("challenge has the wrong length")
    body, mac = raw[:24], raw[24:]
    want = hmac.new(passkey_hmac_key(), purpose.encode() + b"\0" + body,
                    hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(mac, want):
        raise PasskeyError("challenge was not issued here for this purpose")
    if int.from_bytes(body[16:24], "big") < int(time.time()):
        raise PasskeyError("challenge expired")
    return raw


def passkey_challenge_spend(raw):
    """Single use: O_EXCL on a record named for the challenge, the same
    mechanism as portal_spend_jti. False if it was used before, or if it
    has expired: the deadline is rechecked HERE, at consumption, because the
    check at the start of a ceremony can pass just before expiry and the
    openssl run and the lock wait come after it."""
    if int.from_bytes(raw[16:24], "big") < int(time.time()):
        return False
    return portal_spend_jti(passkey_b64u(raw),
                            int.from_bytes(raw[16:24], "big"), "passkey-spent")


def passkey_client_data(raw, kind, purpose, rp_id):
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise PasskeyError("clientDataJSON is not JSON")
    if not isinstance(data, dict):
        raise PasskeyError("clientDataJSON is not an object")
    if data.get("type") != kind:
        raise PasskeyError("clientDataJSON type is not %s" % kind)
    if data.get("crossOrigin") is True:
        raise PasskeyError("cross-origin ceremony")
    if not passkey_origin_ok(data.get("origin"), rp_id):
        raise PasskeyError("origin does not match the passkey's host")
    return passkey_challenge_check(data.get("challenge"), purpose)


def passkey_auth_data(auth, rp_id, attested=False):
    """(sign_count, credential_id or None) from authenticatorData, after the
    rpIdHash and the user-presence and user-verification flags."""
    if len(auth) < 37:
        raise PasskeyError("authenticatorData too short")
    if not hmac.compare_digest(auth[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("rpIdHash does not match the passkey's host")
    flags = auth[32]
    if not flags & 0x01:
        raise PasskeyError("user presence flag not set")
    if not flags & 0x04:
        raise PasskeyError("user verification flag not set")
    count = int.from_bytes(auth[33:37], "big")
    if not attested:
        return count, None
    if not flags & 0x40 or len(auth) < 55:
        raise PasskeyError("no attested credential data")
    length = int.from_bytes(auth[53:55], "big")
    credential = auth[55:55 + length]
    if not 1 <= length <= 1023 or len(credential) != length:
        raise PasskeyError("malformed credential id")
    return count, credential


def passkey_signature_ok(spki, message, signature):
    """ECDSA P-256 / SHA-256 through openssl, as portal_signature_ok does for
    Ed25519. A DER P-256 signature is at most 72 bytes."""
    if not 8 <= len(signature) <= 72:
        return False
    pem = ("-----BEGIN PUBLIC KEY-----\n"
           + base64.encodebytes(spki).decode("ascii")
           + "-----END PUBLIC KEY-----\n")
    with tempfile.TemporaryDirectory(prefix="passkey.", dir=portal_dir("verify")) as work:
        paths = {name: os.path.join(work, name) for name in ("key.pem", "msg", "sig")}
        for name, data in (("key.pem", pem.encode()), ("msg", message), ("sig", signature)):
            with open(paths[name], "wb") as handle:
                handle.write(data)
        try:
            done = subprocess.run(
                [OPENSSL, "dgst", "-sha256", "-verify", paths["key.pem"],
                 "-signature", paths["sig"], paths["msg"]],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
    return done.returncode == 0


def passkey_register_purpose(epoch):
    """The registration challenge is bound to the store's epoch, so one
    issued before a portal transfer or a password change cannot commit
    after it (the box may belong to someone else by then)."""
    return "register:%d" % epoch


def passkey_register_precheck(label):
    """The refusals that do not need the browser's answer. Run BEFORE
    navigator.credentials.create(), so a device is never left holding a
    credential the box has already decided to refuse."""
    if not isinstance(label, str) or not PASSKEY_LABEL_RE.fullmatch(label.strip()):
        raise PasskeyError("give the passkey a name (up to 64 characters)")
    if len(passkey_load(strict=True)["credentials"]) >= PASSKEY_MAX:
        raise PasskeyError("this box already has %d passkeys" % PASSKEY_MAX)


def passkey_register(body, host, session=""):
    """Verify a navigator.credentials.create() result and store it. Called
    only from an authenticated settings request; returns the new entry.

    `session` is the portal or passkey session cookie that authorized the
    request, if any. It is judged again under the store lock, because
    removing the authorizing passkey takes the same lock: an add that passed
    the check at the door cannot commit after its passkey has been removed."""
    rp_id = passkey_rp_id(host)
    if not rp_id:
        raise PasskeyError("passkeys need the box's DNS name, not an IP address")
    label = body.get("label")
    if not isinstance(label, str) or not PASSKEY_LABEL_RE.fullmatch(label.strip()):
        raise PasskeyError("give the passkey a name (up to 64 characters)")
    if body.get("alg") != PASSKEY_ES256:
        raise PasskeyError("only ES256 passkeys are supported")
    credential = passkey_unb64u(body.get("id"), limit=1400)
    client = passkey_unb64u(body.get("clientDataJSON"))
    auth = passkey_unb64u(body.get("authenticatorData"))
    spki = passkey_unb64u(body.get("spki"), limit=200)
    if len(spki) != 91 or not spki.startswith(PASSKEY_P256_SPKI) or spki[26] != 4:
        raise PasskeyError("not a P-256 public key")
    epoch = passkey_load(strict=True)["epoch"]
    raw = passkey_client_data(client, "webauthn.create",
                              passkey_register_purpose(epoch), rp_id)
    count, attested = passkey_auth_data(auth, rp_id, attested=True)
    if not hmac.compare_digest(attested, credential):
        raise PasskeyError("credential id does not match the authenticator data")
    with passkey_lock():
        doc = passkey_load(strict=True)
        if doc["epoch"] != epoch:
            raise PasskeyError("the box's sign-in state changed; start again")
        if session and not portal_session_fresh(session):
            raise PasskeyError("this sign-in ended or is too old to add a passkey; "
                               "sign in again")
        if len(doc["credentials"]) >= PASSKEY_MAX:
            raise PasskeyError("this box already has %d passkeys" % PASSKEY_MAX)
        if passkey_find(doc, passkey_b64u(credential)):
            raise PasskeyError("that passkey is already registered")
        if not passkey_challenge_spend(raw):
            raise PasskeyError("challenge already used or expired")
        entry = {"id": passkey_b64u(credential), "spki": passkey_b64u(spki), "rp_id": rp_id,
                 "label": label.strip(), "created": int(time.time()), "last_used": 0,
                 "sign_count": count}
        doc["credentials"].append(entry)
        passkey_save(doc)
    return entry


def passkey_user_handle():
    """The WebAuthn user.id for this linux user: opaque, random, stored with
    the credentials, and the same for every passkey this user enrolls.
    Created (and saved) the first time enrollment options are asked for."""
    with passkey_lock():
        doc = passkey_load(strict=True)
        if not doc["user"]:
            doc["user"] = passkey_b64u(secrets.token_bytes(16))
            passkey_save(doc)
        return doc["user"]


def passkey_enroll_options(label):
    """Everything the enrollment options need, read under ONE hold of the
    store lock: the checks, the user handle and the epoch the challenge is
    bound to. A portal transfer holds the same lock from clearing the store
    to publishing the new identity, so options can never be issued, at the
    new epoch, to a browser the OLD identity authorized."""
    with passkey_lock():
        passkey_register_precheck(label)
        doc = passkey_load(strict=True)
        if not doc["user"]:
            doc["user"] = passkey_b64u(secrets.token_bytes(16))
            passkey_save(doc)
        return doc


def passkey_authenticate(body):
    """Verify a navigator.credentials.get() result and mint its session.
    Returns the session cookie value; raises PasskeyError otherwise.

    The session is published INSIDE the lock that removal, a password change
    and a transfer also take, after the credential and the epoch have been
    rechecked: a sign-in that loses such a race is refused instead of
    answering success with a cookie that the verifier will reject, and a
    session can never be published after the revocation that should have
    covered it."""
    credential = passkey_b64u(passkey_unb64u(body.get("id"), limit=1400))
    client = passkey_unb64u(body.get("clientDataJSON"))
    auth = passkey_unb64u(body.get("authenticatorData"))
    signature = passkey_unb64u(body.get("signature"), limit=200)
    handle = body.get("userHandle")
    doc = passkey_load(strict=True)
    verified_epoch = doc["epoch"]
    cred = passkey_find(doc, credential)
    if cred is None:
        raise PasskeyError("unknown credential")
    if handle not in (None, "") and not hmac.compare_digest(str(handle), doc["user"]):
        raise PasskeyError("user handle belongs to another account")
    raw = passkey_client_data(client, "webauthn.get", "login", cred["rp_id"])
    count, _ = passkey_auth_data(auth, cred["rp_id"])
    message = auth + hashlib.sha256(client).digest()
    if not passkey_signature_ok(passkey_unb64u(cred["spki"]), message, signature):
        raise PasskeyError("signature does not verify")
    with passkey_lock():
        doc = passkey_load(strict=True)
        if doc["epoch"] != verified_epoch:
            # A password change or transfer landed after this assertion was
            # checked: it belongs to the old state. Sign in again.
            raise PasskeyError("sign-in state changed meanwhile")
        cred = passkey_find(doc, credential)
        if cred is None:
            raise PasskeyError("passkey removed meanwhile")
        stored = cred.get("sign_count", 0)
        if (count or stored) and count <= stored:
            raise PasskeyError("sign count went backwards: a cloned authenticator?")
        # Replay last, so a refused assertion never burns its challenge.
        if not passkey_challenge_spend(raw):
            raise PasskeyError("challenge already used or expired")
        cred.update(sign_count=count, last_used=int(time.time()))
        passkey_save(doc)
        try:
            return passkey_session_new(credential, doc["epoch"])
        except OSError as exc:
            sys.stderr.write("agent-box-settings: passkey session write failed: %s\n" % exc)
            raise PasskeyUnavailable("could not start the session; try again")


def passkey_remove(credential_id):
    """Remove one passkey. Idempotent through cleanup: if the credential is
    already gone (an earlier attempt saved the removal but could not end a
    session), this still sweeps its session records, and answers True when
    it removed the credential OR a leftover session, so a retry finishes the
    job and the page can refresh. False only when there was nothing at all."""
    with passkey_lock():
        doc = passkey_load(strict=True)
        kept = [c for c in doc["credentials"] if c["id"] != credential_id]
        existed = len(kept) != len(doc["credentials"])
        if existed:
            doc["credentials"] = kept
            passkey_save(doc)
    swept = passkey_revoke_sessions(credential_id)
    if swept is None:
        raise PasskeyUnavailable(
            "passkey removed, but a session could not be ended; remove it again")
    return existed or swept > 0


def passkey_bump_epoch(clear=False):
    """End every passkey session at once: raise the store's epoch, which no
    older session record carries. Unlike a scan of the session files this
    cannot miss a record that is unreadable right now or one a concurrent
    sign-in publishes later: the verifier compares epochs on every use. A
    box with no store has no passkey session, so nothing is created. With
    `clear`, the credentials and the user handle go too (a transfer)."""
    if not WEB_SESSION_DIR:
        return
    with passkey_lock():
        passkey_bump_epoch_locked(clear)


def passkey_bump_epoch_locked(clear=False):
    """passkey_bump_epoch for a caller that already holds passkey_lock."""
    if not WEB_SESSION_DIR:
        return
    # strict: if the store cannot be read, nothing may be reported done.
    doc = passkey_load(strict=True)
    if not os.path.exists(passkey_store_path()):
        return
    doc["epoch"] += 1
    if clear:
        doc["credentials"] = []
        doc["user"] = ""
    passkey_save(doc)


def passkey_remove_all():
    """Forget every passkey and end their sessions: a portal transfer hands
    this box to another owner (#774), whose box the old owner's passkeys
    must not open. The epoch bump also voids a registration challenge issued
    before the transfer."""
    passkey_bump_epoch(clear=True)
    if passkey_revoke_sessions(None) is None:
        raise PasskeyUnavailable("could not end every passkey session")


# The passkey sign-in page (issue #999), served WITHOUT auth at
# /<user>/auth/passkey/ once a passkey exists. Inline script and style under
# a nonce CSP, like the receive page; it talks only to its own two JSON
# routes. "next" is where to go afterwards, kept inside this user's tree.
PASSKEY_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Sign in - Agent Box</title>
<style nonce="@NONCE@">
body{margin:0;min-height:100vh;background:#0d1117;color:#e6edf3;font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}
main{max-width:420px;margin:0 auto;padding:12vh 20px 48px}
section{padding:24px;border:1px solid #30363d;border-radius:10px;background:#161b22}
p{margin:0 0 4px;color:#8b949e;font-size:13px}h1{margin:0 0 16px;font-size:22px;font-weight:600}
button{width:100%;padding:12px;border:0;border-radius:8px;background:#238636;color:#fff;font:inherit;font-weight:600;cursor:pointer}
button[disabled]{opacity:.6;cursor:default}#status{min-height:1.5em;margin-top:14px;color:#8b949e}
#status.err{color:#f85149}a{color:#58a6ff}
</style></head><body><main><section>
<p>Agent Box &middot; @USER@</p><h1>Sign in</h1>
<button id="go" type="button">Continue with passkey</button>
<div id="status" role="status" aria-live="polite"></div>
<p style="margin-top:18px">No passkey on this device? <a href="@HOME@?pw=1">Sign in with the box password</a>.</p>
@PORTAL@</section></main>
<script nonce="@NONCE@">
(function () {
  "use strict";
  var api = "@API@", next = "@NEXT@";
  var go = document.getElementById("go"), status = document.getElementById("status");
  function say(text, bad) { status.textContent = text; status.className = bad ? "err" : ""; }
  function b64u(buf) {
    var bytes = new Uint8Array(buf), text = "";
    for (var i = 0; i < bytes.length; i++) text += String.fromCharCode(bytes[i]);
    return btoa(text).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
  }
  function unb64u(text) {
    var pad = text.replace(/-/g, "+").replace(/_/g, "/");
    while (pad.length % 4) pad += "=";
    var raw = atob(pad), out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function post(path, body) {
    return fetch(api + path, {method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
      .then(function (r) { return r.json().catch(function () { return {ok: false}; }); });
  }
  if (!window.PublicKeyCredential || !navigator.credentials) {
    go.disabled = true;
    say("This browser cannot use passkeys.", true);
    return;
  }
  function start() {
    go.disabled = true;
    say("Waiting for your passkey...");
    post("options", {}).then(function (options) {
      if (!options.ok) throw new Error(options.reason || "unavailable");
      // No allowCredentials: the device offers the passkeys it holds for
      // this site, and the box finds the account from the one chosen.
      return navigator.credentials.get({publicKey: {challenge: unb64u(options.challenge),
        rpId: location.hostname, userVerification: "required", allowCredentials: [],
        timeout: 120000}});
    }).then(function (cred) {
      var r = cred.response;
      return post("login", {id: b64u(cred.rawId), clientDataJSON: b64u(r.clientDataJSON),
        authenticatorData: b64u(r.authenticatorData), signature: b64u(r.signature),
        userHandle: r.userHandle ? b64u(r.userHandle) : null});
    }).then(function (result) {
      if (!result.ok) throw new Error(result.reason || "refused");
      say("Signed in.");
      location.replace(next);
    }).catch(function (error) {
      go.disabled = false;
      // Cancelling is not a failure worth alarming anyone over, and it
      // never creates anything: sign-in only ever reads passkeys.
      if (error && error.name === "NotAllowedError") say("Cancelled. Try again, or use the box password.");
      else say("That did not work: " + (error && error.message || "unknown error"), true);
    });
  }
  go.addEventListener("click", start);
  // Arriving here means the visitor was refused and a passkey exists, so
  // ask at once instead of waiting for a second click. A browser that
  // wants a tap first refuses with NotAllowedError and the button stays.
  start();
})();
</script></body></html>
"""


def passkey_signin_host(creds):
    """The name to send a browser to for a passkey sign-in, or "" to stay.
    A passkey is bound to the name it was enrolled on (its RP ID), and the
    session cookie is host-only, so signing in anywhere else cannot work."""
    for cred in creds:
        host = cred.get("rp_id", "")
        # A name that only redirects to the primary cannot host a sign-in:
        # sending a browser there would bounce back and loop.
        if host and host != "localhost" and host not in WEB_ALIASES \
                and PASSKEY_HOST_RE.fullmatch(host):
            return host
    return ""


def passkey_next(raw):
    """A safe place to go after sign-in: a path inside this user's tree."""
    if (isinstance(raw, str) and raw.startswith(TERM_HOME) and len(raw) <= 2048
            and "//" not in raw and "\\" not in raw
            and not re.search(r"[\x00-\x20<>\"']", raw)
            and not re.search(r"(^|/)(\.|\.\.|%2e|\.%2e|%2e\.|%2e%2e)(/|\?|#|$)", raw, re.I)):
        return raw
    return TERM_HOME


def passkey_page(nonce, next_path):
    user = os.environ.get("AGENT_BOX_SETTINGS_USER", "agent")
    # One sign-in page: a portal box keeps its portal link here too.
    portal = ('<p><a href="%s">Open this box from your portal page</a>.</p>'
              % html.escape(_PORTAL_TARGET, quote=True)) if _PORTAL_TARGET else ""
    values = {
        "@NONCE@": nonce,
        "@USER@": html.escape(user),
        "@HOME@": html.escape(TERM_HOME, quote=True),
        "@API@": json.dumps(TERM_BASE + "/auth/passkey/")[1:-1],
        "@NEXT@": json.dumps(next_path)[1:-1],
        "@PORTAL@": portal,
    }
    # One pass, so a marker inside an inserted value (a return path may
    # contain "@PORTAL@") is never substituted again.
    return re.sub("|".join(map(re.escape, values)),
                  lambda m: values[m.group(0)], PASSKEY_PAGE)


def passkey_session_new(credential_id, epoch):
    value = secrets.token_urlsafe(32)
    now = int(time.time())
    portal_write_json_atomic(portal_record_path("sessions", value), {
        "kind": "passkey", "credential": credential_id, "epoch": epoch,
        "created": now, "expires": now + PASSKEY_SESSION_TTL}, ".session.")
    return value


def passkey_revoke_sessions(credential_id):
    """Delete the passkey session records of one credential, or of all
    (None); returns how many it removed, or None when a record that should
    go could not be removed. This is housekeeping: what ENDS a session is
    its credential going away or the epoch moving on, both checked on every
    use, so an unreadable record here cannot keep anyone signed in."""
    try:
        names = os.listdir(portal_dir("sessions"))
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    removed = 0
    ok = True
    for name in names:
        if name.startswith("."):
            continue                    # a writer's temp file, not a record
        path = os.path.join(portal_dir("sessions"), name)
        try:
            with open(path) as handle:
                record = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get("kind") == "passkey" and (
                credential_id is None or record.get("credential") == credential_id):
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                ok = False
    return removed if ok else None


# --- Compare-and-swap the portalUser identity (issue #774) ------------
# AGENT_BOX_PORTAL_USER is read once, at process start, from whatever the
# unit's environment declared. That is fine for a box provisioned once for
# one account, but a control plane that recycles a warm box -- provision it
# under an internal, non-login identity, then hand it to the first paying
# customer -- has no narrow way to change that mapping: today it would have
# to rewrite host configuration and re-run `agentbox apply`, or redeploy.
#
# This section adds that lever, authenticated by the same portal signing
# key as a handover token but under a DIFFERENT audience and action claim,
# so neither a handover token nor any other token the portal signs can
# reach it. The new mapping lives in a small state file under
# WEB_SESSION_DIR rather than in the process environment, so it takes
# effect immediately -- no unit restart, no `agentbox apply` -- and survives
# both a daemon restart and a host reboot, because it is read fresh on
# every request rather than cached at import time.
PORTAL_ADMIN_AUD = "agent-box-portal-user"
PORTAL_IDENTITY_LOCK_WAIT = 10


class PortalTransferBusy(Exception):
    """Raised by portal_identity_lock instead of running the body."""


def portal_configured():
    """True once this box has portal integration set up at all.

    Independent of the CURRENT portalUser, which portal_user_current() may
    report as empty on a box provisioned for handover but never yet
    assigned an identity -- deliberately so, since bootstrapping that first
    identity through this same compare-and-swap (from "" to the internal
    pool identity) is a legitimate use of it.
    """
    return bool(PORTAL_ISSUER and PORTAL_JWKS_URL and WEB_SESSION_DIR)


def portal_identity_path():
    return os.path.join(portal_dir("identity"), "current.json")


def portal_identity_read():
    """{} if never written; None if present but unusable (fail closed)."""
    try:
        with open(portal_identity_path()) as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def portal_identity_write(sub, request_id):
    """Atomically replace the persisted identity mapping.

    Same tempfile-in-directory + os.replace dance as portal_session_new:
    a reader either sees the whole old document or the whole new one.
    """
    path = portal_identity_path()
    record = {"sub": sub, "requestId": request_id, "updated": int(time.time())}
    portal_write_json_atomic(path, record, ".identity.")


def portal_user_current():
    """The portalUser this box currently answers to.

    A completed transfer (see _portal_user_transfer) overrides whatever
    AGENT_BOX_PORTAL_USER the unit's environment declared at process
    start; absent one, that declared value is the whole mapping, exactly
    as it was before issue #774.
    """
    record = portal_identity_read()
    if record is None:
        return ""
    sub = record.get("sub")
    if isinstance(sub, str) and sub:
        return sub
    return PORTAL_USER


def portal_handoff_enabled():
    """Whether /auth/handoff and /auth/verify serve this user at all."""
    return bool(portal_configured() and portal_user_current())


@contextlib.contextmanager
def portal_identity_lock():
    """Serialize one read-decide-write of the identity mapping.

    Same shape as sessions_lock (issue #254), for the same reason: a
    compare-and-swap that ran unlocked could let two concurrent transfer
    requests both read "current == from" and both believe they won, with
    the second write silently discarding the first's revocation. Fails
    CLOSED -- a lock that cannot be taken refuses the request rather than
    running it unlocked.
    """
    path = portal_identity_path() + ".lock"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        lock = open(path, "a", encoding="utf-8")
    except OSError as exc:
        raise PortalTransferBusy(
            "cannot open %s: %s" % (path, exc.strerror or exc))
    try:
        deadline = time.monotonic() + PORTAL_IDENTITY_LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise PortalTransferBusy(
                        "timed out after %ss waiting for %s: %s"
                        % (PORTAL_IDENTITY_LOCK_WAIT, path,
                           exc.strerror or exc))
                time.sleep(0.05)
    except BaseException:
        lock.close()
        raise
    try:
        yield
    finally:
        lock.close()


def portal_transfer_marked(request_id, exp):
    """True once the transfer's replay marker exists (written now, or
    already there). False if it could not be written, which the caller
    reports as an incomplete transfer rather than a success."""
    portal_spend_jti(request_id, exp, "transfer-spent")
    return os.path.exists(portal_record_path("transfer-spent", request_id))


def portal_revoke_sessions(sub):
    """Unlink every live session record minted for `sub`.

    Same directory portal_prune already scans, the same way: there is no
    index from a portal user id to its sessions, and adding one is more
    state to keep consistent for a path this rare. Missing or unreadable
    records are left for portal_prune, same as there.
    """
    try:
        names = os.listdir(portal_dir("sessions"))
    except OSError:
        return
    for name in names:
        path = os.path.join(portal_dir("sessions"), name)
        try:
            with open(path) as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            continue
        if record.get("sub") == sub:
            with contextlib.suppress(OSError):
                os.unlink(path)


def portal_admin_claims(token):
    """Verify a portalUser-transfer management token; see portal_claims.

    A separate audience from "agent-box" (used by handover tokens) means
    an ordinary handover token -- or any other token the portal signs with
    the same key for a different purpose -- cannot reach this route no
    matter who holds it; the `act` claim narrows it further, in case the
    portal ever signs a second kind of token under this same audience.
    `from` is validated the same way portal_claims already validates
    `sub`: a length bound only, matching web.portalUser, which is an
    opaque string with no charset rule of its own.

    Returns the verified payload with `to` and `requestId` added as
    aliases for `sub` and `jti` -- the same claims a handover token
    carries, read here for a different purpose (the identity to move TO,
    and this request's own idempotency key).
    """
    payload = portal_claims(token, expected_aud=PORTAL_ADMIN_AUD)
    if payload.get("act") != "portal-user-transfer":
        raise ValueError("wrong action")
    from_sub = payload.get("from")
    if not isinstance(from_sub, str) or len(from_sub) > 256:
        raise ValueError("missing or malformed from")
    payload["to"] = payload["sub"]
    payload["requestId"] = payload["jti"]
    return payload


# --- The file drop at /<user>/downloads/ (issues #132, #630) ----------
# Caddy used to serve this tree itself, with `root` + `file_server`. That is
# not an access-control boundary, and caddy documents it as not being one: a
# site root is not a filesystem sandbox and file_server follows symlinks out
# of it. Caddy also serves every user's drop under ONE identity, which is in
# each of their download groups -- so a symlink an agent dropped in its own
# /var/lib/agent-box-downloads/<user> was followed under that shared
# identity, and /alice/downloads/link, authenticated as alice, returned bob's
# file (issue #630). The per-user auth had authorized a path; something else
# was opened.
#
# So this daemon serves the drop instead. It runs as the ONE user whose tree
# it is, which puts the kernel's own permission check back underneath the
# HTTP one, and it resolves the request path with the confinement built into
# the resolution rather than checked around it -- see dl_open for why that
# distinction is the whole fix.

# The caddy-readable backing dir ~/downloads points at, from the unit. Empty
# on a box that renders no drop, which 404s the route rather than guessing a
# path.
DOWNLOADS_DIR = os.environ.get("AGENT_BOX_DOWNLOADS_DIR", "")
DL_BASE = TERM_BASE + "/downloads"
# Budgets for one resolution: generous for any real tree, small enough that a
# symlink chain an agent wrote cannot spin a request thread.
DL_MAX_LINKS = 16
DL_MAX_STEPS = 256
# Streaming chunk, and the cap on one index page (a drop with more entries
# than this is a directory nobody reads in a browser anyway).
DL_CHUNK = 64 * 1024
DL_MAX_ENTRIES = 2000


class DownloadRefused(Exception):
    """A request path resolution will not serve. The message is shown to
    the reader, so it says what was wrong with the path and never what
    happens to be on the filesystem around it."""


def dl_components(rel):
    """The percent-decoded components of one path under DL_BASE, or None
    if the request is malformed.

    Decoding happens AFTER the split on "/", so a %2F inside a name can
    never introduce a separator; a component that still holds one -- or a
    NUL -- after decoding is refused rather than reinterpreted. Bytes that
    are not valid UTF-8 survive as surrogates, which is the form os.open
    and os.scandir already speak, so a file whose name is not UTF-8 stays
    reachable."""
    comps = []
    for raw in rel.split("/"):
        if raw in ("", "."):
            continue
        comp = urllib.parse.unquote(raw, errors="surrogateescape")
        if "/" in comp or "\0" in comp:
            return None
        comps.append(comp)
    return comps


def dl_open(root, comps):
    """Open what `comps` names under `root`, returning (fd, os.stat_result).

    Confinement here is a property of the RESOLUTION, not a check around
    it. Every component is opened with O_NOFOLLOW relative to the fd of the
    directory just opened, so no path string is ever handed back to the
    kernel to re-resolve, and there is no window between deciding a path is
    inside the drop and opening it. That window is what a realpath()-then-
    open() check leaves open, and swapping a symlink into it is how an agent
    would defeat one (issue #630). What comes back here is an fd on the exact
    inode this walk reached: a symlink planted a microsecond later cannot
    change what it refers to, because nothing looks the path up again.

    A symlink IS followed -- `ln -s ~/build/report.pdf ~/downloads/` is a
    reasonable thing for an agent to do -- but followed the way openat2's
    RESOLVE_IN_ROOT follows one: the target is resolved from the drop, so an
    absolute target restarts at the drop's root and ".." at the root stays at
    the root. A link out of the tree therefore names something that is not
    there, instead of reaching a sibling user's file.

    Raises DownloadRefused for a path resolution rejects, and OSError
    (ENOENT, EACCES, ...) for one the kernel does."""
    # O_NONBLOCK so a FIFO left in the drop cannot park a request -- and with
    # it one server thread -- inside open() indefinitely; it changes nothing
    # for a regular file or a directory. Rejecting the FIFO is the caller's
    # job, once fstat has said what this is.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    stack = [os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)]
    try:
        todo = list(reversed(comps))
        links = 0
        steps = 0
        while todo:
            steps += 1
            if steps > DL_MAX_STEPS:
                raise DownloadRefused("that path takes too many steps to "
                                      "resolve")
            comp = todo.pop()
            if comp == "..":
                # Clamped at the root: the drop has no parent as far as this
                # resolver is concerned, exactly as under RESOLVE_IN_ROOT.
                if len(stack) > 1:
                    os.close(stack.pop())
                continue
            try:
                fd = os.open(comp, flags, dir_fd=stack[-1])
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.EMLINK):
                    raise
                # O_NOFOLLOW refused a symlink (ELOOP on linux, EMLINK on
                # some others). Read the target and resolve it here, where
                # the clamp applies, rather than handing the kernel a path it
                # would resolve from /.
                links += 1
                if links > DL_MAX_LINKS:
                    raise DownloadRefused("that path has too many symbolic "
                                          "links in it")
                target = os.readlink(comp, dir_fd=stack[-1])
                if target.startswith("/"):
                    while len(stack) > 1:
                        os.close(stack.pop())
                todo.extend(reversed(
                    [p for p in target.split("/") if p and p != "."]))
                continue
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                if todo:
                    os.close(fd)
                    raise DownloadRefused("not a directory")
                return fd, info
            stack.append(fd)
        fd = stack.pop()
        return fd, os.fstat(fd)
    finally:
        for spare in stack:
            os.close(spare)


def dl_range(header, size):
    """One `Range: bytes=...` header against a file of `size` bytes.

    Returns (first, last) inclusive for a range to honour, None when there
    is none to honour -- absent, malformed, or multi-range, all of which
    RFC 9110 lets a server answer with the whole body -- and () for a range
    that is unsatisfiable, which owes a 416."""
    spec = (header or "").strip()
    if not spec.lower().startswith("bytes="):
        return None
    spec = spec[len("bytes="):].strip()
    if "," in spec:
        return None
    first, sep, last = spec.partition("-")
    if not sep:
        return None
    first, last = first.strip(), last.strip()
    try:
        if not first:
            # A suffix range: the last N bytes of the file.
            length = int(last)
            if length <= 0:
                return ()
            start, end = max(0, size - length), size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return ()
    return (start, min(end, size - 1))


def dl_display(name):
    """A filename as HTML. A name is bytes to the kernel, so it need not be
    valid UTF-8; the undecodable bytes arrive here as surrogates, which no
    encoder can represent -- replace them rather than fail the whole
    listing for one oddly named file."""
    return html.escape(name.encode("utf-8", "replace").decode("utf-8"))


def dl_rows(fd):
    """One directory's entries for the index, directories first and then
    case-folded by name: (name, kind, size, mtime).

    Read from the OPEN fd dl_open returned, so the listing describes the
    directory the walk actually reached rather than whatever the path names
    by the time the page renders. Nothing is followed: a symlink is listed
    as a link, and clicking it resolves under the same clamp as any other
    path."""
    rows = []
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind = "dir"
            elif stat.S_ISLNK(info.st_mode):
                kind = "link"
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
            else:
                kind = "other"
            rows.append((entry.name, kind, info.st_size, info.st_mtime))
            if len(rows) >= DL_MAX_ENTRIES:
                break
    rows.sort(key=lambda row: (row[1] != "dir", row[0].lower()))
    return rows


DL_STYLE = """<style>
:root { color-scheme: light dark; }
body { margin: 0; padding: 1.5rem;
       font: 14px/1.5 ui-sans-serif, system-ui, sans-serif; }
h1 { font-size: 1.1rem; margin: 0 0 .25rem; }
p.note { margin: 0 0 1rem; opacity: .7; }
table { border-collapse: collapse; width: 100%; max-width: 60rem; }
th, td { text-align: left; padding: .35rem .75rem .35rem 0;
         border-bottom: 1px solid rgba(128,128,128,.3); }
td.num { text-align: right; padding-right: 1.5rem;
         font-variant-numeric: tabular-nums; }
td.kind { opacity: .7; }
</style>"""


def render_download_index(rel, rows):
    """The browsable index of one directory in the drop.

    Deliberately a page of its own rather than the settings shell: it
    carries no script and opens no event stream, so a listing of files
    somebody else's agent wrote is as inert as the listing of names it
    is."""
    here = "/" + "/".join(rel) if rel else "/"
    items = []
    if rel:
        items.append('<tr><td><a href="../">../</a></td>'
                     '<td class="kind">up</td><td class="num"></td>'
                     '<td></td></tr>')
    for name, kind, size, mtime in rows:
        href = urllib.parse.quote(name, safe="", errors="surrogateescape")
        slash = "/" if kind == "dir" else ""
        items.append(
            '<tr><td><a href="%s%s">%s%s</a></td><td class="kind">%s</td>'
            '<td class="num">%s</td><td>%s</td></tr>' % (
                href, slash, dl_display(name), slash,
                "" if kind == "file" else kind,
                human_size(size) if kind == "file" else "",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
            ))
    if not items:
        items.append('<tr><td colspan="4">This drop is empty.</td></tr>')
    if len(rows) >= DL_MAX_ENTRIES:
        # The cap is not a hint: past it the rows shown are an arbitrary
        # slice of the directory, so say so rather than letting a reader
        # conclude a file is not there.
        items.append('<tr><td colspan="4">Listing stops at %d entries; '
                     'the rest are still reachable by name.</td></tr>'
                     % DL_MAX_ENTRIES)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, "
        "initial-scale=1\"><title>%s &mdash; downloads</title>%s</head><body>"
        "<h1>%s</h1><p class=\"note\">Files %s dropped for you.</p>"
        "<table><thead><tr><th>Name</th><th></th><th class=\"num\">Size</th>"
        "<th>Modified</th></tr></thead><tbody>%s</tbody></table>"
        "</body></html>" % (
            html.escape(USER), DL_STYLE,
            dl_display(here), html.escape(USER), "".join(items),
        ))


# --- Temporary resumable uploads (issue #898) -------------------------

RECEIVE_BASE = TERM_BASE + "/receive"
RECEIVE_CHUNK_MAX = RECEIVE_CONTENT_BLOCK
RECEIVE_IO_CHUNK = 64 << 10
RECEIVE_PATCH_IDLE_SECONDS = 30
RECEIVE_PATCH_TOTAL_SECONDS = 300
RECEIVE_PRUNE_INTERVAL_SECONDS = 60
RECEIVE_PAGE_RE = re.compile(
    "^" + re.escape(RECEIVE_BASE) + r"/([A-Za-z0-9_-]{16,64})/?$"
)
RECEIVE_CREATE_RE = re.compile(
    "^" + re.escape(RECEIVE_BASE)
    + r"/([A-Za-z0-9_-]{16,64})/files/?$"
)
RECEIVE_FILE_RE = re.compile(
    "^" + re.escape(RECEIVE_BASE)
    + r"/([A-Za-z0-9_-]{16,64})/files/upload/?$"
)

# This page is intentionally public and inert. The capability lives after
# the URL's #, which a browser never sends in an HTTP request, and JavaScript
# attaches it explicitly to only the three TUS requests below. The page has
# no ambient box credential and the capability cannot reach any other route.
RECEIVE_PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Send files to __USER__</title>
<style nonce="__NONCE__">
:root{color-scheme:light dark}body{margin:0;background:#0d1117;color:#e6edf3;
font:15px/1.5 system-ui,sans-serif}.card{max-width:38rem;margin:8vh auto;
padding:1.5rem;border:1px solid #30363d;border-radius:10px;background:#161b22}
h1{font-size:1.35rem;margin:0 0 .5rem}p{color:#8b949e}input{display:block;
margin:1rem 0;width:100%}.drop{display:block;margin:1rem 0;padding:2rem 1rem;
border:2px dashed #484f58;border-radius:8px;text-align:center;cursor:pointer;
transition:border-color .15s,background .15s}.drop strong,.drop span{display:block;
overflow-wrap:anywhere}.drop span{margin-top:.25rem;color:#8b949e}.drop.dragging{
border-color:#58a6ff;background:#1f6feb26}.drop:focus-within{outline:2px solid
#58a6ff;outline-offset:2px}.drop.disabled{opacity:.6;cursor:not-allowed}
#file{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;
clip-path:inset(50%);white-space:nowrap;border:0}
progress{width:100%;height:1rem;margin-top:1rem}#status{min-height:1.5rem}
#queue{list-style:none;margin:0;padding:0}#queue li{padding:.25rem 0;
border-top:1px solid #30363d;overflow-wrap:anywhere;color:#8b949e}
#queue li.done{color:#3fb950}#queue li.error{color:#f85149}
</style></head><body data-slot="__SLOT__"><main class="card">
<h1>Send files to __USER__</h1>
<p>This private link accepts a limited number of resumable uploads. It does
not grant access to the terminal or any existing files.</p>
<label id="drop" class="drop" for="file"><strong id="prompt">Drop files here</strong>
<span>or tap to choose them</span><input id="file" type="file" multiple></label>
<progress id="progress" aria-label="Upload progress" value="0" max="1"></progress>
<p id="status" role="status"></p>
<ul id="queue" aria-label="Files"></ul>
</main><script nonce="__NONCE__">
(() => {
  'use strict';
  const slot = document.body.dataset.slot;
  const token = location.hash.slice(1);
  const drop = document.getElementById('drop');
  const input = document.getElementById('file');
  const prompt = document.getElementById('prompt');
  const progress = document.getElementById('progress');
  const status = document.getElementById('status');
  const queue = document.getElementById('queue');
  const MAX_FILES = __MAX_FILES__;
  let uploading = false;
  // /<user>/receive/<slot>/ -> /<user>/receive/
  const base = location.pathname.replace(/[^/]+\/?$/, '');
  const validToken = token.startsWith(slot + '.') &&
    /^[A-Za-z0-9_.-]+$/.test(token);
  const master = token.slice(slot.length + 1);
  const encoder = new TextEncoder();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const hex = bytes => Array.from(bytes, byte =>
    byte.toString(16).padStart(2, '0')).join('');
  const b64 = value => {
    const bytes = encoder.encode(value);
    let binary = '';
    for (const byte of bytes) binary += String.fromCharCode(byte);
    return btoa(binary);
  };
  // One link carries up to MAX_FILES slots, each bound to one file. Slot 0
  // is the link itself; the rest are HMAC-SHA256 of its secret, the same
  // derivation agent-box-receive uses when it mints them.
  const derive = async (label, index, size) => {
    const key = await crypto.subtle.importKey(
      'raw', encoder.encode(master), {name: 'HMAC', hash: 'SHA-256'},
      false, ['sign']);
    const mac = await crypto.subtle.sign('HMAC', key, encoder.encode(
      'agent-box-receive-v1\n' + label + '\n' + index));
    return hex(new Uint8Array(mac)).slice(0, size);
  };
  const lanes = [];
  const lane = async index => {
    if (!lanes[index]) {
      let id = slot;
      let bearer = token;
      if (index > 0) {
        id = await derive('slot', index, 24);
        bearer = id + '.' + await derive('secret', index, 64);
      }
      const collection = base + id + '/files';
      lanes[index] = {collection, resource: collection + '/upload',
                      bearer};
    }
    return lanes[index];
  };
  const auth = l => ({'Authorization': 'Bearer ' + l.bearer,
                      'Tus-Resumable': '1.0.0'});
  const metadata = (file, content) => 'filename ' + b64(file.name) +
    ',fingerprint ' + b64(file.name + '\n' + file.size + '\n' +
                          file.lastModified) + ',content ' + b64(content);
  const contentEtag = content => '"' + content + '"';
  // One bar for the whole batch: bytes of finished files plus the bytes of
  // the file in flight, over the total size of every selected file.
  const tally = {done: 0, total: 0};
  const bar = offset => {
    progress.max = Math.max(tally.total, 1);
    progress.value = Math.min(tally.done + offset, progress.max);
    return Math.floor(100 * progress.value / progress.max);
  };
  const show = (text, offset) => {
    const percent = bar(offset);
    status.textContent = text + ' ' + percent + '%';
  };
  const contentId = async (file, label) => {
    const leaves = [];
    let checked = 0;
    show('Checking ' + label + '...', 0);
    while (checked < file.size) {
      const end = Math.min(checked + __HASH_CHUNK__, file.size);
      const block = await file.slice(checked, end).arrayBuffer();
      leaves.push(new Uint8Array(
        await crypto.subtle.digest('SHA-256', block)));
      checked = end;
      show('Checking ' + label + '...', 0);
    }
    const prefix = encoder.encode(
      'agent-box-content-v1\n' + file.size + '\n');
    const tree = new Uint8Array(prefix.length + leaves.length * 32);
    tree.set(prefix);
    leaves.forEach((leaf, index) => tree.set(leaf, prefix.length + index * 32));
    return 'sha256-tree-v1:' + hex(new Uint8Array(
      await crypto.subtle.digest('SHA-256', tree)));
  };
  const fail = async response => {
    let detail = '';
    try { detail = (await response.text()).trim(); } catch (_) {}
    throw new Error(detail || ('Upload request failed (' + response.status + ')'));
  };
  // What one slot holds: nothing yet (free), a file (bound), a transfer that
  // failed its content check (dead), or no such slot (absent).
  const probe = async (l, extra) => {
    const headers = auth(l);
    if (extra) Object.assign(headers, extra);
    const response = await fetch(l.resource, {method: 'HEAD', headers,
                                              cache: 'no-store'});
    // Only the link's first slot says how many files it was minted for.
    const files = Number(response.headers.get('Agent-Box-Link-Files')) || 0;
    if (response.status === 404) return {state: 'free', files};
    if (response.status === 403) return {state: 'absent', files};
    if (response.status === 422) return {state: 'dead', files};
    if (response.status === 412) return {state: 'changed', files};
    if (!response.ok) return fail(response);
    const complete = response.headers.get('Upload-Complete') === '?1';
    return {
      state: 'bound', complete, files,
      offset: Number(response.headers.get('Upload-Offset')),
      content: complete
        ? (response.headers.get('ETag') || '').replace(/^"|"$/g, '')
        : response.headers.get('Upload-Content'),
    };
  };
  const survey = async () => {
    const first = await lane(0);
    const head = await probe(first);
    if (head.state === 'absent') {
      throw new Error('This upload link is invalid, expired, or revoked.');
    }
    const slots = [Object.assign({lane: first}, head)];
    // A link minted before multi-file support reports no count: one file.
    // A slot revoked on its own is skipped, not taken for the end.
    const count = Math.min(head.files || 1, MAX_FILES);
    for (let index = 1; index < count; index++) {
      const l = await lane(index);
      const info = await probe(l);
      if (info.state !== 'absent') slots.push(Object.assign({lane: l}, info));
    }
    return slots;
  };
  const create = async (l, file, details) => {
    const headers = auth(l);
    headers['Upload-Length'] = String(file.size);
    headers['Upload-Metadata'] = details;
    const response = await fetch(l.collection, {method: 'POST', headers});
    if (!response.ok) return fail(response);
    return Number(response.headers.get('Upload-Offset') || '0');
  };
  async function send(file, slots, caption) {
    const content = await contentId(file, caption);
    let target = slots.find(s => s.state === 'bound' && s.content === content);
    let offset;
    if (target) {
      if (target.complete) {
        // Trust the bytes, not the metadata: the server confirms the
        // completed file's content before this one is skipped.
        const verified = await probe(
          target.lane, {'If-Match': contentEtag(content)});
        if (verified.state !== 'bound') {
          throw new Error('This link is already bound to a different file.');
        }
        return;
      }
      // An unfinished slot may have moved since it was cached, for example
      // after an earlier file with the same bytes ran out of retries.
      const fresh = await probe(target.lane);
      if (fresh.state !== 'bound' || fresh.content !== content) {
        throw new Error('This link is already bound to a different file.');
      }
      if (fresh.complete) {
        target.complete = true;
        return;
      }
      offset = fresh.offset;
    } else {
      target = slots.find(s => s.state === 'free');
      if (!target) {
        throw new Error(slots.length === 1
          ? 'This link is already bound to a different file.'
          : 'This link accepts at most ' + slots.length +
            ' files and all of them are in use.');
      }
      try {
        offset = await create(target.lane, file, metadata(file, content));
      } catch (error) {
        // The server may have stored the file even though the answer never
        // arrived. Ask, so a later file does not pick the same slot again.
        let now;
        try { now = await probe(target.lane); } catch (_) { throw error; }
        if (now.state === 'bound' || now.state === 'dead') {
          Object.assign(target, now);
        }
        if (now.state !== 'bound' || now.content !== content) throw error;
        // Created after all: carry on with the bytes it holds.
        if (now.complete) return;
        offset = now.offset;
      }
      target.state = 'bound';
      target.content = content;
      target.complete = false;
    }
    const l = target.lane;
    show('Uploading ' + caption + '...', offset);
    let failures = 0;
    while (offset < file.size) {
      const end = Math.min(offset + __CHUNK__, file.size);
      const headers = auth(l);
      headers['Upload-Offset'] = String(offset);
      headers['Content-Type'] = 'application/offset+octet-stream';
      try {
        const response = await fetch(l.resource, {
          method: 'PATCH', headers, body: file.slice(offset, end)
        });
        if (!response.ok) await fail(response);
        offset = Number(response.headers.get('Upload-Offset'));
        failures = 0;
        show('Uploading ' + caption + '...', offset);
      } catch (error) {
        if (++failures > 6) throw error;
        show('Connection interrupted; resuming...', offset);
        await sleep(Math.min(1000 * (2 ** failures), 15000));
        const resumed = await probe(l);
        if (resumed.state !== 'bound' || resumed.content !== content) {
          throw error;
        }
        // A timed-out or cut-off chunk can still persist bytes. Count only
        // failures that made no progress, so a slow link is not abandoned.
        if (resumed.offset > offset) failures = 0;
        offset = resumed.offset;
      }
    }
    target.complete = true;
  }
  const row = file => {
    const item = document.createElement('li');
    item.textContent = file.name + ' - waiting';
    queue.appendChild(item);
    return item;
  };
  const mark = (item, file, text, kind) => {
    item.textContent = file.name + ' - ' + text;
    item.className = kind || '';
  };
  const upload = async (files, note) => {
    uploading = true;
    input.disabled = true;
    drop.classList.add('disabled');
    prompt.textContent = files.length === 1 ? files[0].name
                                            : files.length + ' files';
    queue.textContent = '';
    tally.done = 0;
    tally.total = files.reduce((sum, file) => sum + file.size, 0);
    bar(0);
    const rows = files.map(row);
    let done = 0;
    let lastError = '';
    try {
      const slots = await survey();
      for (let n = 0; n < files.length; n++) {
        const file = files[n];
        const caption = files.length === 1 ? file.name
          : file.name + ' (' + (n + 1) + ' of ' + files.length + ')';
        try {
          await send(file, slots, caption);
          done++;
          tally.done += file.size;
          bar(0);
          mark(rows[n], file, 'done', 'done');
        } catch (error) {
          lastError = error.message;
          mark(rows[n], file, error.message, 'error');
        }
      }
      if (done === files.length) {
        status.textContent = files.length === 1
          ? 'Upload complete. You may close this page.'
          : 'Uploaded ' + done + ' of ' + files.length +
            ' files. You may close this page.';
        progress.max = Math.max(tally.total, 1);
        progress.value = progress.max;
      } else {
        status.textContent = files.length === 1 ? lastError
          : 'Uploaded ' + done + ' of ' + files.length + ' files.';
      }
    } catch (error) {
      status.textContent = error.message;
    }
    if (note) status.textContent += ' ' + note;
    uploading = false;
    input.disabled = false;
    input.value = '';
    drop.classList.remove('disabled');
  };
  if (!validToken) {
    status.textContent = 'This upload link is incomplete.';
  } else {
    // A drop hands over every dragged item, folders included, and there is
    // no accept filter as in the file dialog. Folders are skipped here.
    const dropped = transfer => {
      const files = [];
      let folders = 0;
      const items = Array.from(transfer.items || []);
      if (items.length) {
        for (const item of items) {
          if (item.kind !== 'file') continue;
          const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
          if (entry && entry.isDirectory) { folders++; continue; }
          const file = item.getAsFile();
          if (file) files.push(file);
        }
      } else {
        files.push(...transfer.files);
      }
      return {files, folders};
    };
    const selectFiles = (files, folders) => {
      if (uploading) return;
      const note = folders
        ? 'Skipped ' + folders + (folders === 1 ? ' folder' : ' folders') +
          '; choose files only.' : '';
      if (!files.length) {
        input.value = '';
        prompt.textContent = 'Drop files here';
        status.textContent = note || 'Choose at least one file.';
        return;
      }
      upload(files, note);
    };
    const stopDrag = event => {
      event.preventDefault();
      event.stopPropagation();
    };
    document.addEventListener('dragover', event => event.preventDefault());
    document.addEventListener('drop', event => event.preventDefault());
    drop.addEventListener('dragenter', event => {
      stopDrag(event);
      if (!uploading) drop.classList.add('dragging');
    });
    drop.addEventListener('dragover', event => {
      stopDrag(event);
      if (!uploading) drop.classList.add('dragging');
    });
    drop.addEventListener('dragleave', event => {
      stopDrag(event);
      drop.classList.remove('dragging');
    });
    drop.addEventListener('drop', event => {
      stopDrag(event);
      drop.classList.remove('dragging');
      const result = dropped(event.dataTransfer);
      selectFiles(result.files, result.folders);
    });
    input.addEventListener('change', () => selectFiles(
      Array.from(input.files), 0));
  }
})();
</script></body></html>'''


def receive_page(slot, nonce):
    return (RECEIVE_PAGE.replace("__USER__", html.escape(USER))
            .replace("__SLOT__", slot)
            .replace("__NONCE__", nonce)
            .replace("__CHUNK__", str(RECEIVE_CHUNK_MAX))
            .replace("__HASH_CHUNK__", str(RECEIVE_CONTENT_BLOCK))
            .replace("__MAX_FILES__", str(RECEIVE_MAX_FILES)))


def receive_metadata(raw):
    """Parse the small TUS metadata header into decoded UTF-8 values."""
    if not raw or len(raw) > 8192:
        raise ValueError("missing or oversized upload metadata")
    result = {}
    for item in raw.split(","):
        key, separator, encoded = item.strip().partition(" ")
        if (not separator
                or key not in ("filename", "fingerprint", "content")
                or key in result):
            raise ValueError("invalid upload metadata")
        try:
            value = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise ValueError("invalid upload metadata")
        if not value or len(value.encode("utf-8")) > 1024:
            raise ValueError("invalid upload metadata")
        result[key] = value
    if set(result) != {"filename", "fingerprint", "content"}:
        raise ValueError(
            "filename, fingerprint, and content metadata are required")
    if not RECEIVE_CONTENT_RE.fullmatch(result["content"]):
        raise ValueError("invalid content fingerprint")
    return result


def receive_offset(record):
    if record.get("status") == "complete":
        return record["length"]
    try:
        value = os.path.getsize(receive_partial_path(record["slot"]))
    except OSError:
        return None
    return value if value <= record.get("length", -1) else None


class ReceiveContentMismatch(Exception):
    pass


class ReceiveRevoked(Exception):
    pass


def receive_finalize(record, offset):
    """Publish a fully written partial, including after a daemon crash.

    The file bytes are fsynced before the last PATCH response. If the process
    stops between that fsync and publish(), the next HEAD observes a complete
    partial and finishes the same idempotent link/write/unlink sequence.
    """
    if (record.get("status") == "uploading"
            and offset == record.get("length")):
        partial = receive_partial_path(record["slot"])
        revoked = receive_revoked_path(record["slot"])
        try:
            content, sha256, size = receive_content_digests(
                partial, cancel_path=revoked)
        except InterruptedError:
            receive_remove_locked(record["slot"], record)
            raise ReceiveRevoked()
        expected = record.get("content")
        if (size != record["length"]
                or (expected is not None
                    and not secrets.compare_digest(content, expected))):
            record.update({"status": "failed",
                           "failure": "content_mismatch",
                           "failed": int(time.time())})
            receive_write(record)
            with contextlib.suppress(OSError):
                os.unlink(partial)
            receive_fsync_dir(RECEIVE_PARTIAL_DIR)
            raise ReceiveContentMismatch()
        if receive_is_revoked(record["slot"]):
            receive_remove_locked(record["slot"], record)
            raise ReceiveRevoked()
        final_name = receive_publish(partial, record["name"], record["slot"])
        record.update({"status": "complete",
                       "final_name": final_name,
                       "sha256": sha256,
                       "completed": int(time.time())})
        receive_write(record)
        with contextlib.suppress(OSError):
            os.unlink(partial)
        receive_fsync_dir(RECEIVE_PARTIAL_DIR)
    return record


# --- Web chat app (installable PWA) -------------------------------------
# A phone-friendly entry point to this workspace: one flat conversation, like
# the WhatsApp self-chat, whose messages the box's message router delivers to
# the right session (agent-box-chat; lib/chat-store.py holds the log both
# share). Everything lives under BASE, so it sits behind exactly the auth the
# settings page does (portal cookie, login cookie or basic auth, in Caddy)
# and its POSTs pass the same _same_origin CSRF guard. Nothing here is
# reachable without the box's own login.
#
# This daemon only ACCEPTS a message (appends it to the log, durably, and
# answers 202) and serves history. Routing can take minutes (a model call and
# a session start) and runs in agent-box-chat serve, under the supervisor.
CHAT_BASE = BASE + "/chat"
CHAT_API = CHAT_BASE + "/api/"
CHAT_BODY_MAX = 96 * 1024
CHAT_HISTORY_MESSAGES = 200   # how far back a fresh app load goes
CHAT_CID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CHAT_ICON_RE = re.compile(r"icon-(180|192|512)\.png")
CHAT_HOST_RE = re.compile(r"[A-Za-z0-9.:-]{1,200}")
CHAT_ICONS = {}

CHAT_STYLE = """
@@include:chat.css@@
"""

CHAT_SCRIPT = """
@@include:chat.js@@
"""

CHAT_SERVICE_WORKER = """
@@include:chat-sw.js@@
"""

CHAT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="robots" content="noindex">
<meta name="theme-color" content="@COLOR@">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="@SHORT@">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<link rel="manifest" href="manifest.webmanifest" crossorigin="use-credentials">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-192.png">
<title>@TITLE@</title>
<style nonce="@NONCE@">@STYLE@</style>
</head>
<body>
<div id="chat" data-api="api/" data-sw="sw.js" data-title="@TITLE@" data-rev="@REV@">
<div id="top">
<header>
  <span id="status" title="Connecting"></span>
  <h1>@USER@<small>@HOST@</small></h1>
  <button type="button" id="thread" hidden></button>
  <button type="button" id="notify" title="Notify me" aria-label="Notify me" hidden>@ICON_BELL@</button>
  <a id="workspace" href="@WORKSPACE@" title="Open the terminal workspace" aria-label="Terminal">@ICON_TERM@</a>
  <a id="settings" href="@SETTINGS@" title="Settings" aria-label="Settings">@ICON_GEAR@</a>
</header>
<div id="signin" hidden>Your sign-in to this box expired. <a href="./">Sign in again</a></div>
<div id="update" hidden>A new version is ready. <a href="./" id="update-reload">Reload</a></div>
</div>
<main id="messages" aria-live="polite"></main>
<div id="bottom">
<div id="quote" hidden><span id="quote-text"></span>
  <button type="button" id="quote-clear" title="Do not quote" aria-label="Do not quote">@ICON_X@</button></div>
<div id="chips" hidden></div>
<form id="composer" autocomplete="off">
  <button type="button" id="attach" title="Attach files" aria-label="Attach files">@ICON_CLIP@</button>
  <button type="button" id="mic" title="Record a voice message" aria-label="Record a voice message">@ICON_MIC@</button>
  <input type="file" id="file" multiple hidden>
  <textarea id="text" rows="1" placeholder="Message" aria-label="Message" enterkeyhint="enter"></textarea>
  <button type="submit" id="send" title="Send" aria-label="Send">@ICON_SEND@</button>
</form>
</div>
</div>
<script nonce="@NONCE@">@SCRIPT@</script>
</body>
</html>
"""


def chat_host(handler):
    host = handler.headers.get("Host", "")
    return host if CHAT_HOST_RE.fullmatch(host) else "agent-box"


def chat_color(host):
    """One colour per workspace, so two installed apps are told apart at a
    glance on a home screen."""
    digest = hashlib.sha256((USER + "@" + host).encode()).digest()
    # A hue from the hash, not a pick from a short palette: eight fixed
    # colours collided one box in eight. Fixed lightness and saturation keep
    # the white glyph readable on every hue.
    hue = int.from_bytes(digest[:2], "big") % 360
    red, green, blue = colorsys.hls_to_rgb(hue / 360, 0.36, 0.65)
    return "#%02x%02x%02x" % (round(red * 255), round(green * 255), round(blue * 255))


def chat_manifest(host):
    color = chat_color(host)
    return {
        # id, start_url and scope are this workspace's own path: two
        # workspaces on one box (two users) install as two apps.
        "id": CHAT_BASE + "/",
        "name": "%s @ %s" % (USER, host),
        "short_name": USER[:12],
        "description": "Messages to the %s workspace on %s" % (USER, host),
        "start_url": CHAT_BASE + "/",
        "scope": CHAT_BASE + "/",
        "display": "standalone",
        "background_color": color,
        "theme_color": color,
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }


CHAT_ICON_GLYPH = """\
@@include:chat-icon-glyph.b64@@
"""
CHAT_GLYPH_CACHE = []


def chat_glyph():
    """The Agent box potato (docs/potato.svg) as 512x512 8-bit RGBA rows on a
    transparent ground, shipped as base64 PNG (unfiltered, so decoding needs
    only zlib). It is drawn inside the maskable safe zone. Decoded once."""
    if not CHAT_GLYPH_CACHE:
        raw = base64.b64decode("".join(CHAT_ICON_GLYPH.split()))
        pos, idat, width = 8, b"", 0
        while pos < len(raw):
            length, tag = struct.unpack(">I4s", raw[pos:pos + 8])
            body = raw[pos + 8:pos + 8 + length]
            if tag == b"IHDR":
                width = struct.unpack(">I", body[:4])[0]
            elif tag == b"IDAT":
                idat += body
            pos += 12 + length
        data = zlib.decompress(idat)
        stride = width * 4 + 1
        CHAT_GLYPH_CACHE.append((width, [data[i * stride + 1:(i + 1) * stride] for i in range(width)]))
    return CHAT_GLYPH_CACHE[0]


def chat_icon_png(size, color):
    """The potato on a full-bleed square in the workspace colour, so two
    installed apps differ on a home screen. Square and unrounded: iOS and
    Android mask it themselves. Cached per size and colour."""
    key = (size, color)
    if key in CHAT_ICONS:
        return CHAT_ICONS[key]
    bg = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    width, glyph = chat_glyph()
    ratio = width / size
    rows = bytearray()
    for py in range(size):
        rows.append(0)
        y0 = int(py * ratio)
        y1 = max(y0 + 1, int((py + 1) * ratio))
        for px in range(size):
            x0 = int(px * ratio)
            x1 = max(x0 + 1, int((px + 1) * ratio))
            acc = [0, 0, 0]
            count = 0
            for gy in range(y0, y1):
                row = glyph[gy]
                for gx in range(x0, x1):
                    r, g, b, a = row[gx * 4:gx * 4 + 4]
                    acc[0] += bg[0] + (r - bg[0]) * a // 255
                    acc[1] += bg[1] + (g - bg[1]) * a // 255
                    acc[2] += bg[2] + (b - bg[2]) * a // 255
                    count += 1
            rows.extend(v // count for v in acc)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
           + chunk(b"IEND", b""))
    CHAT_ICONS[key] = png
    return png


def chat_public(record):
    """The fields a record may carry to the browser: an allow-list, so a field
    added to the log later does not leak by being there."""
    return {k: record[k] for k in ("t", "id", "text", "re", "at", "session", "action", "error", "cid", "files")
            if k in record}


def chat_history(after, epoch):
    # One read supplies the epoch AND the records of a delta, so a compaction
    # between two reads can never pair the old epoch's offset with the new file.
    # A client on another epoch (or with no cursor) gets a full load instead.
    if epoch and after > 0:
        current, end, records = chat_read(after)
        if current == epoch:
            fresh = {r.get("id") for _, r in records if r.get("t") == "in"}
            # The message each record belongs to: an answer's question, or
            # the message a claim, route, cancel or ack is about.
            missing = {(r.get("re") if r.get("t") == "out" else r.get("id"))
                       for _, r in records}
            missing -= fresh
            older = []
            if missing:
                # An answer whose question the client may not hold (it was
                # older than the first load's window): send the question and
                # its records too. The client keeps only the ones it lacks.
                whole, _, everything = chat_read(0)
                if whole != epoch:
                    missing = None   # compacted meanwhile: reload in full
                else:
                    older = [r for off, r in everything
                             if off < after
                             and (r.get("re") if r.get("t") == "out" else r.get("id")) in missing]
            if missing is not None:
                return {"epoch": current, "next": end, "full": False,
                        "older": [chat_public(r) for r in older],
                        "records": [chat_public(r) for _, r in records]}
    current, end, records = chat_read(0)
    ins = [i for i, (_, r) in enumerate(records) if r.get("t") == "in"]
    start = ins[-CHAT_HISTORY_MESSAGES] if len(ins) > CHAT_HISTORY_MESSAGES else 0
    # A message still waiting to route stays visible however old it is:
    # it blocks every later one, and its error and Cancel are the fix. So does
    # the message a shown answer belongs to: the app cannot place an answer
    # whose question it was not given.
    shown = {r.get("id") for _, r in records[start:] if r.get("t") == "in"}
    wanted = {m["id"] for m in chat_fold(records)
              if m["state"] == "pending" and m["id"] not in shown}
    wanted.update(r.get("re") for _, r in records[start:]
                  if r.get("t") == "out" and r.get("re") not in shown)
    older = [r for _, r in records[:start]
             if (r.get("re") if r.get("t") == "out" else r.get("id")) in wanted]
    return {"epoch": current, "next": end, "full": True,
            "records": [chat_public(r) for r in older + [r for _, r in records[start:]]]}


def chat_accept(text, quoted, cid, files=()):
    """Append an owner message; the existing id when this client id was
    already accepted (a retry after a lost response), or None when it was
    accepted so long ago that a compaction dropped the message itself."""
    def accept():
        records = chat_read(0)[2]
        if cid:
            for _, record in reversed(records):
                if record.get("t") == "in" and record.get("cid") == cid:
                    # A retry: make sure the first attempt's directory sync
                    # took before this one is acknowledged too.
                    _chat_sync_tree()
                    return record["id"]
            if cid in chat_receipts():
                return None
        if files:
            # Checked under the writer lock: a compaction sweep cannot delete
            # an unreferenced upload between this and the append.
            checked = chat_media_files(files)
        else:
            checked = []
        messages = chat_fold(records)
        if sum(1 for m in messages if m["state"] == "pending") >= CHAT_MAX_PENDING:
            raise ChatFull("%d messages are already waiting to route" % CHAT_MAX_PENDING)
        parent = None
        if isinstance(quoted, str) and quoted.startswith("o"):
            # An answer quoted: pin the owner message it belongs to now, while
            # the answer is still in the log. A compaction before the worker
            # routes this message must not leave the router without the
            # session the quote points at.
            parent = next((m["id"] for m in messages
                           if any(a["id"] == quoted for a in m.get("answers") or [])), None)
            if parent is None:
                raise ChatBadQuote("the answer you quoted is no longer available")
        mid = chat_new_id("w")
        record = {"t": "in", "id": mid, "text": text, "re": quoted, "cid": cid, "rp": parent}
        if checked:
            record["files"] = checked
        _chat_append_locked(record)
        return mid
    return chat_locked(accept)


def chat_cancel(mid):
    """Withdraw a message still waiting to route. Under the log's lock, so it
    cannot land while the worker has claimed the message for a route."""
    def cancel():
        for message in chat_fold(chat_read(0)[2]):
            if message["id"] == mid:
                if message["state"] != "pending" or message["claimed"]:
                    return False
                _chat_append_locked({"t": "cancel", "id": mid})
                return True
        return False
    return chat_locked(cancel)


class Handler(http.server.BaseHTTPRequestHandler):
    """Serve the authenticated settings UI and its actions."""

    server_version = "agent-box-settings/1"

    def _under_base(self, path):
        """True if request path is BASE or under BASE. Caddy strips nothing,
        so we match the full public path."""
        return path == BASE or path == BASE + "/" or path.startswith(BASE + "/")

    def _send_html(self, body, status=200, send_body=True):
        """One HTML response. send_body=False writes the headers and stops,
        which is what a HEAD on the file drop needs: a response to HEAD
        that carried a body would be read as the start of the next
        one."""
        data = body.encode("utf-8")
        stages = getattr(_request_local, "timings", None) or []
        self.send_response(status)
        if stages:
            self.send_header("Server-Timing", ", ".join(
                "%s;dur=%.1f" % (re.sub(r"[^A-Za-z0-9_-]", "_", n), d * 1000)
                for n, d in stages))
            # Wall clock, not the sum: stages nest (secrets run inside
            # profiles), so adding them up would count that time twice.
            if (time.monotonic() - getattr(_request_local, "started",
                                           time.monotonic())
                    >= SLOW_RENDER_SECONDS):
                sys.stderr.write("settings: slow render %s\n" % " ".join(
                    "%s=%.2fs" % (n, d) for n, d in stages))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _send_json(self, obj, status=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _send_empty(self, status, headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, str(value))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _receive_error(self, status, message, extra=None):
        data = (message + "\n").encode("utf-8")
        try:
            self.send_response(status)
            for name, value in (extra or {}).items():
                self.send_header(name, str(value))
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # An interrupted PATCH is expected to disappear before its error
            # response is written; its received bytes and offset are already
            # durable. Do not turn a resumable network failure into a daemon
            # traceback, or try to write a second error on the dead socket.
            self.close_connection = True

    def _receive_record(self, slot):
        record = receive_authorized(
            slot, self.headers.get("Authorization", ""))
        if record is None:
            self._receive_error(
                403, "This upload link is invalid, expired, or revoked.")
        return record

    def _receive_verify(self):
        """Caddy forward_auth check before it forwards an upload body."""
        token_slot, _secret = receive_parse_authorization(
            self.headers.get("Authorization", ""))
        forwarded = urllib.parse.urlparse(
            self.headers.get("X-Forwarded-Uri", "")).path
        match = (RECEIVE_CREATE_RE.fullmatch(forwarded)
                 or RECEIVE_FILE_RE.fullmatch(forwarded))
        path_slot = match.group(1) if match else None
        if (token_slot and token_slot == path_slot
                and receive_authorized(
                    token_slot, self.headers.get(
                        "Authorization", "")) is not None):
            self._send_empty(204)
            return
        self._receive_error(
            403, "This upload link is invalid, expired, or revoked.")

    def _receive_page(self, slot, send_body=True):
        receive_prune()
        nonce = secrets.token_urlsafe(18)
        data = receive_page(slot, nonce).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'nonce-%s'; "
            "style-src 'nonce-%s'; connect-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'" % (nonce, nonce),
        )
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    @staticmethod
    def _receive_link_headers(record):
        """Tell the page how many slots the link was minted with.

        Only a link's first record carries the count. A link minted before
        multi-file support has none, and the page reads that as one file.
        """
        files = record.get("files")
        if isinstance(files, int) and files > 0:
            return {"Agent-Box-Link-Files": files}
        return {}

    def _receive_headers(self, record, offset):
        headers = {
            "Tus-Resumable": "1.0.0",
            "Upload-Offset": offset,
            "Upload-Length": record["length"],
            "Upload-Metadata": record["metadata"],
            "Upload-Expires": email.utils.formatdate(
                record["expires"], usegmt=True),
        }
        if record.get("status") == "complete":
            headers["Upload-Complete"] = "?1"
            if record.get("content"):
                headers["ETag"] = '"' + record["content"] + '"'
            if record.get("sha256"):
                headers["Upload-SHA256"] = record["sha256"]
            # HTTP headers are Latin-1 in BaseHTTPRequestHandler. Percent
            # encoding preserves an arbitrary UTF-8 browser filename while
            # keeping this convenience response header ASCII-only.
            headers["Upload-Filename"] = urllib.parse.quote(
                record.get("final_name", ""), safe="")
        elif record.get("content"):
            # The partial upload changes after each PATCH, so its target
            # identity is resume metadata rather than an HTTP entity tag.
            headers["Upload-Content"] = record["content"]
        headers.update(self._receive_link_headers(record))
        return headers

    def _receive_create(self, slot):
        if self.headers.get("Tus-Resumable") != "1.0.0":
            self._receive_error(412, "Unsupported resumable upload version.",
                                {"Tus-Version": "1.0.0"})
            return
        try:
            length = int(self.headers.get("Upload-Length", ""))
        except ValueError:
            length = -1
        try:
            creation_body = int(
                self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            creation_body = -1
        if creation_body != 0:
            self.close_connection = True
            self._receive_error(400, "Upload creation must have an empty body.")
            return
        try:
            metadata = receive_metadata(self.headers.get("Upload-Metadata", ""))
        except ValueError as exc:
            self._receive_error(400, str(exc))
            return
        try:
            if self._receive_record(slot) is None:
                return
            receive_prune()
            with receive_slot_lock(slot):
                with receive_capacity_lock():
                    record = self._receive_record(slot)
                    if record is None:
                        return
                    if record["status"] != "waiting":
                        self._receive_error(
                            409, "This upload link is already bound to a file.",
                            {"Location": RECEIVE_BASE + "/" + slot
                             + "/files/upload"},
                        )
                        return
                    if length < 0 or length > record["max_bytes"]:
                        self._receive_error(
                            413,
                            "The selected file exceeds this link's size limit.",
                            {"Tus-Max-Size": record["max_bytes"]},
                        )
                        return
                    receive_ensure_dirs()
                    free = shutil.disk_usage(RECEIVE_UPLOAD_DIR).free
                    promised = receive_reserved_bytes(exclude=slot)
                    if length + promised + RECEIVE_FREE_RESERVE > free:
                        self._receive_error(
                            507,
                            "The box does not have enough unreserved space "
                            "for this file.",
                        )
                        return
                    partial = receive_partial_path(slot)
                    try:
                        fd = os.open(
                            partial,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL
                            | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                        )
                    except FileExistsError:
                        # Recover the narrow crash window after the empty
                        # partial was created but before the waiting record
                        # became uploading. A non-empty or non-regular path
                        # is never adopted.
                        recovered_fd = None
                        try:
                            recovered_fd = os.open(
                                partial,
                                os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                            )
                            info = os.fstat(recovered_fd)
                            if not stat.S_ISREG(info.st_mode) or info.st_size:
                                os.close(recovered_fd)
                                self._receive_error(
                                    409,
                                    "This upload already has partial data.",
                                )
                                return
                        except OSError:
                            if recovered_fd is not None:
                                with contextlib.suppress(OSError):
                                    os.close(recovered_fd)
                            self._receive_error(
                                409, "This upload already has partial data.")
                            return
                        fd = recovered_fd
                    os.close(fd)
                    receive_fsync_dir(RECEIVE_PARTIAL_DIR)
                    record.update({
                        "status": "uploading",
                        "length": length,
                        "name": receive_safe_name(metadata["filename"]),
                        "metadata": self.headers["Upload-Metadata"],
                        "fingerprint": metadata["fingerprint"],
                        "content": metadata["content"],
                        "upload_created": int(time.time()),
                    })
                    receive_write(record)
                    if length == 0:
                        record = receive_finalize(record, 0)
        except ReceiveContentMismatch:
            self._receive_error(
                422, "Uploaded bytes do not match the selected file.")
            return
        except ReceiveRevoked:
            self._receive_error(410, "This upload link was revoked.")
            return
        except OSError:
            self._receive_error(503, "The upload slot is temporarily unavailable.")
            return
        location = RECEIVE_BASE + "/" + slot + "/files/upload"
        self._send_empty(201, dict(
            self._receive_headers(record, 0), Location=location))

    def _receive_head(self, slot):
        try:
            if self._receive_record(slot) is None:
                return
            with receive_slot_lock(slot):
                record = self._receive_record(slot)
                if record is None:
                    return
                if record["status"] == "waiting":
                    self._receive_error(
                        404, "No file has been started for this link.",
                        self._receive_link_headers(record))
                    return
                if record["status"] == "failed":
                    self._receive_error(
                        422, "Uploaded bytes did not match the selected file.",
                        self._receive_link_headers(record))
                    return
                offset = receive_offset(record)
                if offset is None:
                    self._receive_error(500, "The partial upload is inconsistent.")
                    return
                record = receive_finalize(record, offset)
                headers = self._receive_headers(record, offset)
                if_match = self.headers.get("If-Match")
                if (if_match is not None
                        and if_match.strip() != "*"
                        and (record.get("status") != "complete"
                             or if_match.strip() != headers.get("ETag"))):
                    self._send_empty(412, headers)
                    return
                self._send_empty(200, headers)
        except ReceiveContentMismatch:
            self._receive_error(
                422, "Uploaded bytes do not match the selected file.")
        except ReceiveRevoked:
            self._receive_error(410, "This upload link was revoked.")
        except OSError:
            self._receive_error(503, "The upload slot is temporarily unavailable.")

    def _receive_patch(self, slot):
        if self.headers.get("Tus-Resumable") != "1.0.0":
            self._receive_error(412, "Unsupported resumable upload version.",
                                {"Tus-Version": "1.0.0"})
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != \
                "application/offset+octet-stream":
            self._receive_error(415, "PATCH chunks must be offset octet streams.")
            return
        try:
            declared = int(self.headers.get("Content-Length", ""))
            wanted_offset = int(self.headers.get("Upload-Offset", ""))
        except ValueError:
            declared = wanted_offset = -1
        if declared < 0 or declared > RECEIVE_CHUNK_MAX or wanted_offset < 0:
            self.close_connection = True
            self._receive_error(413 if declared > RECEIVE_CHUNK_MAX else 400,
                                "Invalid upload chunk size or offset.")
            return
        try:
            if self._receive_record(slot) is None:
                return
            with receive_slot_lock(slot):
                record = self._receive_record(slot)
                if record is None:
                    return
                if record["status"] == "waiting":
                    self._receive_error(404, "No file has been started for this link.")
                    return
                if record["status"] == "failed":
                    self._receive_error(
                        422, "Uploaded bytes did not match the selected file.")
                    return
                offset = receive_offset(record)
                if offset is None:
                    self._receive_error(500, "The partial upload is inconsistent.")
                    return
                if wanted_offset != offset:
                    self.close_connection = True
                    self._receive_error(
                        409, "Upload offset does not match the stored file.",
                        {"Upload-Offset": offset, "Tus-Resumable": "1.0.0"},
                    )
                    return
                if record["status"] == "complete":
                    self._send_empty(204, self._receive_headers(record, offset))
                    return
                if declared > record["length"] - offset:
                    self.close_connection = True
                    self._receive_error(413, "Chunk exceeds the declared file size.")
                    return
                if declared + RECEIVE_FREE_RESERVE > \
                        shutil.disk_usage(RECEIVE_UPLOAD_DIR).free:
                    self.close_connection = True
                    self._receive_error(507, "The box is too full to accept this chunk.")
                    return
                partial = receive_partial_path(slot)
                fd = os.open(partial, os.O_WRONLY | os.O_APPEND
                             | getattr(os, "O_NOFOLLOW", 0))
                received = 0
                timed_out = False
                revoked = False
                deadline = time.monotonic() + RECEIVE_PATCH_TOTAL_SECONDS
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_size != offset:
                        self._receive_error(409, "The partial upload changed.")
                        return
                    while received < declared:
                        if receive_is_revoked(slot):
                            revoked = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        self.connection.settimeout(min(
                            RECEIVE_PATCH_IDLE_SECONDS, remaining))
                        try:
                            chunk = self.rfile.read1(min(
                                RECEIVE_IO_CHUNK, declared - received))
                        except (socket.timeout, TimeoutError):
                            timed_out = True
                            break
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        while view:
                            view = view[os.write(fd, view):]
                        received += len(chunk)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                new_offset = offset + received
                if revoked:
                    receive_remove_locked(slot, record)
                    raise ReceiveRevoked()
                if timed_out:
                    self.close_connection = True
                    self._receive_error(
                        408, "Upload chunk timed out.",
                        {"Upload-Offset": new_offset,
                         "Tus-Resumable": "1.0.0"},
                    )
                    return
                if received != declared:
                    self.close_connection = True
                    self._receive_error(
                        400, "Upload chunk ended early.",
                        {"Upload-Offset": new_offset,
                         "Tus-Resumable": "1.0.0"},
                    )
                    return
                if new_offset == record["length"]:
                    record = receive_finalize(record, new_offset)
                self._send_empty(
                    204, self._receive_headers(record, new_offset))
        except ReceiveContentMismatch:
            self._receive_error(
                422, "Uploaded bytes do not match the selected file.")
        except ReceiveRevoked:
            self._receive_error(410, "This upload link was revoked.")
        except OSError:
            self._receive_error(503, "The upload slot is temporarily unavailable.")

    def _send_transcript(self, name):
        """Stream one session's transcript to the browser as a download
        (issue #248).

        The path is resolved from the session RECORD, never from the
        request: the only client input is a session name, which must match
        SESSION_RE and be listed in sessions.json. So this route reads
        exactly the transcripts the sessions panel lists and cannot be
        pointed anywhere else in the home directory.

        Content-Length is the size at open time and a live session keeps
        appending, so send exactly that many bytes: writing past the
        declared length would desync the connection, and a short read
        (a rotated or truncated file) closes it instead of leaving the
        client waiting for bytes that will not come.
        """
        entries = read_sessions()
        if not SESSION_RE.match(name or "") or name not in entries:
            self._send_html("<h1>404</h1><p>No such session.</p>", status=404)
            return
        found = transcript_of(name, entries[name])
        if not found:
            # The panel offers no button in this case, so a request here is
            # a stale page or a hand-made URL: say which of the two states
            # it is rather than implying the session is unknown.
            self._send_html(
                "<h1>404</h1><p>No transcript found for this session yet.</p>",
                status=404,
            )
            return
        path, size, _mtime = found
        try:
            handle = open(path, "rb")
        except OSError:
            self._send_html("<h1>404</h1><p>Transcript is gone.</p>", status=404)
            return
        with handle:
            self.send_response(200)
            # JSONL (one event per line), which is not application/json. An
            # explicit attachment disposition plus nosniff keeps it a
            # download in every browser rather than a rendered page.
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                'attachment; filename="%s"' % download_name(name, path),
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            left = size
            while left > 0:
                chunk = handle.read(min(65536, left))
                if not chunk:
                    # File shrank under us: the body is short, so the
                    # connection must not be reused for another response.
                    self.close_connection = True
                    return
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    # Cancelled download (a long transcript over a phone
                    # link is easy to give up on). Expected, so it ends the
                    # response instead of raising into the server's
                    # handler and logging a traceback per cancel.
                    self.close_connection = True
                    return
                left -= len(chunk)

    def _send_drop(self, rel, body=True):
        """Serve one path under /<user>/downloads/ (issues #132, #630).

        `rel` is the request path with DL_BASE stripped, still
        percent-encoded. Every refusal answers 404: the reader is the
        person the drop belongs to, so the page says which of "not there"
        and "not servable" it is, but the status stays the same either way
        so the route cannot be used to probe the filesystem around the
        drop."""
        if not DOWNLOADS_DIR:
            self._send_html(
                "<h1>404</h1><p>This box serves no file drop.</p>",
                status=404, send_body=body)
            return
        comps = dl_components(rel)
        if comps is None:
            self._send_html(
                "<h1>404</h1><p>That is not a name in this drop.</p>",
                status=404, send_body=body)
            return
        try:
            fd, info = dl_open(DOWNLOADS_DIR, comps)
        except DownloadRefused as exc:
            self._send_html(
                "<h1>404</h1><p>%s.</p>" % html.escape(str(exc)),
                status=404, send_body=body)
            return
        except OSError:
            # ENOENT for a name that is not there, EACCES for one this user
            # cannot read -- and, after dl_open's clamp, for every link that
            # pointed out of the drop, since the drop has no /etc or
            # /var/lib of its own to resolve one into.
            self._send_html(
                "<h1>404</h1><p>No such file in this drop.</p>"
                "<p>A symlink is followed only where it stays inside the "
                "drop, so a link to a file elsewhere reads as a missing "
                "one: move or copy the file in instead.</p>",
                status=404, send_body=body)
            return
        try:
            if stat.S_ISDIR(info.st_mode):
                if not rel.endswith("/"):
                    # Relative links in the index need the trailing slash.
                    self.send_response(301)
                    self.send_header("Location", DL_BASE + rel + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_html(
                    render_download_index(comps, dl_rows(fd)),
                    send_body=body)
            elif stat.S_ISREG(info.st_mode):
                if rel.endswith("/"):
                    # "report.html/" is not a name in this drop -- caddy's
                    # own file_server answered ENOTDIR for it -- and the
                    # distinction is load-bearing beyond tidiness: issue
                    # #631 matches its per-file response headers with `not
                    # path */`, so a FILE served at a path ending in "/"
                    # would arrive exempt from them.
                    self._send_html(
                        "<h1>404</h1><p>That is a file, not a "
                        "directory.</p>", status=404, send_body=body)
                    return
                self._send_file(fd, info, comps[-1] if comps else "", body)
            else:
                # A FIFO, socket or device node an agent left in the drop.
                # It is open (O_NONBLOCK, so opening it blocked nothing) and
                # it is being closed again unread: reading one has no size,
                # no end, and nothing to do with handing over a file.
                self._send_html(
                    "<h1>404</h1><p>Not a regular file.</p>",
                    status=404, send_body=body)
        finally:
            os.close(fd)

    def _send_file(self, fd, info, name, body=True):
        """Stream one file out of the drop from the fd dl_open confined.

        Content-Length is the size at open time, so send exactly that many
        bytes: writing past the declared length desyncs the connection, and
        a short read (the agent truncated the file mid-download) closes it
        rather than leaving the client waiting for bytes that will not
        come. Same contract as _send_transcript above."""
        # Typed from the name, as caddy's file_server typed it. Whether an
        # HTML or SVG artifact in the drop should arrive as an attachment
        # rather than a rendered page is issue #631's question -- this is
        # now the one place that decides it.
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        etag = '"%x-%x"' % (info.st_size, info.st_mtime_ns)
        span = dl_range(self.headers.get("Range"), info.st_size)
        if span == ():
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % info.st_size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if span is None:
            start, left = 0, info.st_size
        else:
            start, left = span[0], span[1] - span[0] + 1
        self.send_response(200 if span is None else 206)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(left))
        # A multi-gigabyte artifact over a phone link gets cancelled and
        # resumed; caddy's file_server answered ranges, so this does too.
        self.send_header("Accept-Ranges", "bytes")
        if span is not None:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (
                span[0], span[1], info.st_size))
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(info.st_mtime))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not body:
            return
        offset = start
        while left > 0:
            try:
                chunk = os.pread(fd, min(DL_CHUNK, left), offset)
            except OSError:
                self.close_connection = True
                return
            if not chunk:
                # The file shrank under us, so the body is short of the
                # length just declared and the connection must not be
                # reused for another response.
                self.close_connection = True
                return
            try:
                self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                # A cancelled download (easy to give up on over a phone
                # link). Expected, so it ends the response instead of
                # raising into the server and logging a traceback per
                # cancel.
                self.close_connection = True
                return
            offset += len(chunk)
            left -= len(chunk)

    def _peer_gone(self):
        """True once the client has closed its end of a stream.

        Server-Sent Events are one-way, so anything readable is EOF (or
        a pipelined request that will never be answered on this
        connection) — either way the stream is over. Checked between
        waits because otherwise a thread sits on the condition variable
        until its next keep-alive write finally fails, holding a slot
        against EVENTS_MAX_STREAMS long after the tab closed.
        """
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
        except (OSError, ValueError):
            return True
        if not readable:
            return False
        try:
            return not self.connection.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True

    def _send_event(self, topic, value):
        """One frame. `value` is the topic's payload, already JSON: the
        session fingerprint's travels as {"fp": ...}, as it always has."""
        if topic == "sessions":
            value = json.dumps({"fp": value})
        self.wfile.write(b"event: " + topic.encode("ascii") + b"\ndata: "
                         + value.encode("utf-8") + b"\n\n")

    def _send_events(self, topics=("sessions",)):
        """Stream session-state changes as Server-Sent Events.

        Held open for the life of the page, so it costs one thread —
        capped at EVENTS_MAX_STREAMS, past which the client keeps its
        polling fallback rather than pinning threads here. Frames are
        `event: <topic>` with that topic's payload (see EVENTS_TOPICS);
        a `:` comment every EVENTS_KEEPALIVE seconds keeps idle
        intermediaries (and the write that notices a vanished client)
        alive.
        """
        start = WATCHER.subscribe(topics)
        if start is None:
            self._send_json({"ok": False, "reason": "busy"}, status=503)
            return
        seq, known = start
        sent = dict.fromkeys(topics, "")

        def send_moved(values):
            moved = False
            for topic in topics:
                if values[topic] and values[topic] != sent[topic]:
                    sent[topic] = values[topic]
                    self._send_event(topic, values[topic])
                    moved = True
            return moved

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # Caddy streams text/event-stream unbuffered on its own; the
            # header is for any other proxy the user puts in front (nginx
            # buffers proxied responses by default, which would stall this).
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            # Reconnect delay for the browser, and an immediate byte so it
            # marks the stream open instead of waiting for the first change.
            self.wfile.write(b"retry: 3000\n\n")
            # Replay the current values straight away: state can have
            # moved between rendering the page and connecting here, and a
            # watcher already running for another tab would have counted
            # that change before this stream existed. The client ignores a
            # fingerprint it is already showing. Empty only while the first
            # sample is still pending, which lands within EVENTS_TICK.
            send_moved(known)
            self.wfile.flush()
            quiet = 0.0
            while True:
                latest, values = WATCHER.wait(seq, EVENTS_SLICE)
                if self._peer_gone():
                    return
                # A change to a topic this stream does not follow wakes it
                # too; that is neither a frame nor a reason to skip the
                # keep-alive.
                seq = latest
                if send_moved(values):
                    quiet = 0.0
                else:
                    quiet += EVENTS_SLICE
                    if quiet < EVENTS_KEEPALIVE:
                        continue
                    quiet = 0.0
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            # The page navigated away or the socket died: nothing to
            # report, the client reconnects if it still wants the feed.
            pass
        finally:
            WATCHER.release(topics)

    # ------------------------------------------------------------ web chat

    def _chat_send(self, data, content_type, cache="no-cache", extra=None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _chat_get(self, path, params):
        rest = path[len(CHAT_BASE):]
        host = chat_host(self)
        if rest == "":
            self._redirect(page=CHAT_BASE + "/")
        elif rest == "/":
            nonce = secrets.token_urlsafe(18)
            title = html.escape("%s @ %s" % (USER, host))
            page = (CHAT_PAGE.replace("@STYLE@", CHAT_STYLE).replace("@SCRIPT@", CHAT_SCRIPT)
                    .replace("@NONCE@", nonce).replace("@TITLE@", title).replace("@REV@", html.escape(CHAT_REV))
                    .replace("@USER@", html.escape(USER)).replace("@HOST@", html.escape(host))
                    .replace("@SHORT@", html.escape(USER[:12])).replace("@COLOR@", chat_color(host))
                    .replace("@WORKSPACE@", html.escape(TERM_HOME))
                    .replace("@SETTINGS@", html.escape(BASE + "/")).replace("@ICON_GEAR@", ICON_GEAR)
                    .replace("@ICON_BELL@", ICON_BELL).replace("@ICON_TERM@", ICON_TERM).replace("@ICON_X@", ICON_X).replace("@ICON_SEND@", ICON_SEND)
                    .replace("@ICON_CLIP@", ICON_CLIP).replace("@ICON_MIC@", ICON_MIC))
            self._chat_send(page.encode("utf-8"), "text/html; charset=utf-8", "no-store", {
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy":
                    "default-src 'none'; script-src 'nonce-%s'; style-src 'nonce-%s'; "
                    "connect-src 'self'; img-src 'self' blob:; media-src blob:; manifest-src 'self'; worker-src 'self'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'" % (nonce, nonce),
            })
        elif rest == "/manifest.webmanifest":
            self._chat_send(json.dumps(chat_manifest(host)).encode(), "application/manifest+json")
        elif rest == "/sw.js":
            self._chat_send(CHAT_SERVICE_WORKER.encode("utf-8"), "text/javascript; charset=utf-8")
        elif CHAT_ICON_RE.fullmatch(rest[1:]):
            size = int(CHAT_ICON_RE.fullmatch(rest[1:]).group(1))
            self._chat_send(chat_icon_png(size, chat_color(host)), "image/png", "max-age=86400")
        elif rest == "/api/history":
            try:
                after = int(params.get("after", ["0"])[0] or "0")
            except ValueError:
                after = 0
            try:
                self._send_json(chat_history(after, params.get("epoch", [""])[0]))
            except (OSError, ChatError) as exc:
                self._send_json({"ok": False, "reason": str(exc)}, status=503)
        elif rest == "/api/version":
            # The page compares this with the rev it was served with, so an
            # app left open for days notices that the box was updated.
            self._send_json({"ok": True, "rev": CHAT_REV})
        elif rest == "/api/events":
            self._send_events(("chat",))
        elif rest.startswith("/api/media/"):
            self._chat_media(rest[len("/api/media/"):], params)
        else:
            self._send_html("<h1>404</h1>", status=404)

    def _chat_media(self, ident, params):
        """One attachment. Only a raster image type found in the file's own
        bytes is ever shown inline; everything else is a download. The type
        and the file name come from the box (sniffed bytes, the log), never
        from the client that uploaded it."""
        opened = chat_media_open(ident) if chat_valid_media(ident) else None
        if opened is None:
            self._send_json({"ok": False, "reason": "not found"}, status=404)
            return
        fd, info = opened
        with os.fdopen(fd, "rb") as handle:
            inline = info["type"] in CHAT_RASTER and params.get("download", [""])[0] != "1"
            name = info["name"]
            ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name)
            self.send_response(200)
            self.send_header("Content-Type", info["type"] if info["type"] in CHAT_RASTER
                             else "application/octet-stream")
            self.send_header("Content-Length", str(info["size"]))
            self.send_header("Content-Disposition", "%s; filename=\"%s\"; filename*=UTF-8''%s" % (
                "inline" if inline else "attachment", ascii_name, urllib.parse.quote(name, safe="")))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; frame-ancestors 'none'")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if self.command == "HEAD":
                return
            remaining = info["size"]
            while remaining > 0:
                block = handle.read(min(1 << 16, remaining))
                if not block:
                    break
                remaining -= len(block)
                self.wfile.write(block)

    def _chat_upload(self):
        """Store one attachment sent as the raw request body (the name rides in
        X-Chat-Name, percent-encoded). The size is checked against
        Content-Length BEFORE any of the body is read, and again while it is
        read; the custom header also makes a cross-site request preflight."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "Content-Length required"}, status=411)
            return
        if length > CHAT_MEDIA_MAX:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "file larger than %d MB" % (CHAT_MEDIA_MAX // (1024 * 1024))},
                            status=413)
            return
        raw_name = self.headers.get("X-Chat-Name")
        if raw_name is None:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "X-Chat-Name required"}, status=400)
            return
        name = urllib.parse.unquote(raw_name[:2048], errors="replace")

        class Body:
            left = length

            def read(_, count):
                data = self.rfile.read(min(count, Body.left))
                Body.left -= len(data)
                return data

        try:
            entry = chat_media_store(Body(), name, length)
        except ChatError as exc:
            self.close_connection = True
            self._send_json({"ok": False, "reason": str(exc)}, status=400)
            return
        if Body.left:
            # The client hung up mid-body: nothing usable was stored.
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(chat_media_dir(), entry["id"]))
            self.close_connection = True
            return
        self._send_json({"ok": True, "file": entry}, status=201)

    def _chat_body(self):
        """The JSON body of a chat API call, or None after answering the
        error. JSON only: a cross-site form cannot send that content type
        without a preflight, on top of the _same_origin guard already run."""
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > CHAT_BODY_MAX:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "message too large"}, status=413)
            return None
        raw = self.rfile.read(length) if length else b""
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            self._send_json({"ok": False, "reason": "JSON body required"}, status=415)
            return None
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict):
            self._send_json({"ok": False, "reason": "bad request"}, status=400)
            return None
        return body

    def _chat_post(self, action):
        if action == "upload":
            try:
                self._chat_upload()
            except (OSError, ChatError) as exc:
                self.close_connection = True
                self._send_json({"ok": False, "reason": str(exc)}, status=503)
            return
        body = self._chat_body()
        if body is None:
            return
        try:
            if action == "send":
                text = body.get("text")
                quoted = body.get("re")
                cid = body.get("cid")
                # Shape only here; the box's copy of each file is checked under
                # the writer lock in chat_accept, after the client-id receipt,
                # so a retry of an accepted send still answers 202.
                files = body.get("files")
                if files and (not isinstance(files, list) or len(files) > CHAT_MEDIA_COUNT):
                    self._send_json({"ok": False, "reason": "at most %d files per message" % CHAT_MEDIA_COUNT},
                                    status=400)
                    return
                if not isinstance(text, str) or (not text.strip() and not files):
                    self._send_json({"ok": False, "reason": "empty message"}, status=400)
                elif len(text) > CHAT_TEXT_MAX:
                    self._send_json({"ok": False, "reason": "message too long"}, status=413)
                elif quoted is not None and not chat_valid_id(quoted):
                    self._send_json({"ok": False, "reason": "bad quote"}, status=400)
                elif cid is not None and not (isinstance(cid, str) and CHAT_CID_RE.fullmatch(cid)):
                    self._send_json({"ok": False, "reason": "bad client id"}, status=400)
                else:
                    try:
                        chat_check_text(text)
                    except ChatError as exc:
                        self._send_json({"ok": False, "reason": str(exc)}, status=400)
                        return
                    try:
                        mid = chat_accept(text.strip(), quoted, cid, files)
                    except ChatFull as exc:
                        self._send_json({"ok": False, "reason": str(exc)}, status=429)
                        return
                    except (ChatBadQuote, ChatError) as exc:
                        self._send_json({"ok": False, "reason": str(exc)}, status=400)
                        return
                    # id None: accepted long ago, already compacted away.
                    self._send_json({"ok": True, "id": mid}, status=202)
            elif action == "cancel":
                mid = body.get("id")
                if not chat_valid_id(mid):
                    self._send_json({"ok": False, "reason": "bad id"}, status=400)
                elif chat_cancel(mid):
                    self._send_json({"ok": True})
                else:
                    self._send_json({"ok": False, "reason": "only a message still waiting to route, and not"
                                     " being routed right now, can be cancelled"}, status=409)
            else:
                self._send_json({"ok": False, "reason": "not found"}, status=404)
        except (OSError, ChatError) as exc:
            self._send_json({"ok": False, "reason": str(exc)}, status=503)

    def _wants_json(self):
        """A portal caller (issue #787): it asks for JSON, so a refusal
        carries {"ok": false, "reason": ...} instead of a page to scrape."""
        return "application/json" in self.headers.get("Accept", "").lower()

    def _sess_error(self, form, text, status):
        """Refuse a /sessions/* POST: JSON for a portal, the page the form
        came from for a browser."""
        if self._wants_json():
            self._send_json({"ok": False, "reason": text}, status=status)
            return
        render = render_home if self._sess_page(form) == TERM_HOME else render_page
        self._send_html(render(text, kind="error"), status=status)

    def _registry_refusal(self, verb, exc, page):
        """Answer a mutation route that could not read the registry
        (issue #279): say so in the journal, where the detail belongs, and
        put a banner in front of the operator, who has no shell here.

        The banner is the visible part of the fix. Silence was the bug: the
        route returned its usual "Session added" while the registry it had
        just republished no longer mentioned any of the other sessions.
        """
        sys.stderr.write("sessions/%s refused: %s\n" % (verb, exc))
        if self._wants_json():
            self._send_json({"ok": False, "reason": "The session list could "
                             "not be read. It clears within a few seconds."},
                            status=503)
            return
        self._redirect("ok=session_registry_unreadable", page)

    def _registry_busy(self, verb, exc, page):
        """Answer a mutation route that could not take the registry lock
        (issue #633): nothing was read and nothing was written, so this is
        a plain "ask again" rather than news about the file.

        503 and not the ok= banner channel, for the one reason the banner
        exists to serve and cannot here: the banner rides a 303, which
        every client -- a browser, a script, this box's own e2e run --
        reads as "the thing you asked for happened". A refusal that is
        indistinguishable from a success in the status line is the shape
        of the bug being fixed, one layer up. The body is still the page
        the form came from, carrying the message, because the operator has
        no shell and a bare 503 tells them nothing.
        """
        sys.stderr.write("sessions/%s refused: %s\n" % (verb, exc))
        if self._wants_json():
            self._send_json({"ok": False, "reason": "The session list is "
                             "being changed by something else, so nothing "
                             "was done. Try again in a few seconds."},
                            status=503)
            return
        # TERM_HOME and not (HOME and SESS_PAGE): /<user>/ is EVERY user's
        # landing page, not only the one whose daemon also serves the vhost
        # root, so a form carrying back=workspace resolves to TERM_HOME for
        # a second web user too - and SESS_PAGE is that user's SETTINGS
        # page. Asking the simpler question answers both.
        render = render_home if page == TERM_HOME else render_page
        self._send_html(
            render("The session list is being changed by something else, so "
                   "nothing was done. That clears within a few seconds "
                   "\u2014 go back and try again.", kind="error"),
            status=503,
        )

    def _redirect(self, query="", page=None):
        target = (page or BASE + "/") + (("?" + query) if query else "")
        self.send_response(303)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # Each value is (text, kind). The ok= channel's name describes the
    # MECHANISM (a message queued across a redirect), not that the news
    # is good - a handful of entries are failures carried on it because
    # the banner is the only page-level feedback there is after a
    # redirect, session_registry_unreadable being the original case
    # (issue #279). Carrying the kind right on the entry, rather than in
    # a side-table of the keys that are secretly errors, makes a future
    # failure-shaped entry that forgets its kind default to rendering
    # green (issue #549) structurally impossible rather than easy to miss.
    OK_MESSAGES = {
        "saved": ("Secret saved. Restart sessions to apply it.", "ok"),
        "deleted": ("Secret deleted. Restart sessions to apply the change.", "ok"),
        "restarted": ("Restart of all sessions requested.", "ok"),
        "session_added": ("Session added \u2014 it starts within a few seconds.", "ok"),
        "session_deleted": ("Session deleted.", "ok"),
        "session_restarted": ("Session restart requested.", "ok"),
        "whatsapp_saved": ("WhatsApp recipient saved. Restart a running Claude session to load its channel.", "ok"),
        "whatsapp_profile_saved": ("WhatsApp routing profile saved. It is used when WhatsApp starts a new session.", "ok"),
        "defang_workspace_saved": ("Defang workspace saved. Restart sessions to apply it.", "ok"),
        "session_stopped": ("Session stopped \u2014 it keeps its place in the list.", "ok"),
        "session_started": ("Session started \u2014 it comes up within a few seconds.", "ok"),
        "session_registry_unreadable": (
            "The session list could not be read, so nothing was changed. "
            "The box moves the unreadable file aside and rebuilds the list "
            "within a few seconds \u2014 reload this page and try again.",
            "error",
        ),
        "update": ("Agent-box update started. This page may be briefly unavailable.", "ok"),
        "rebooting": (("Restart requested. Agent-box will be unavailable for "
                       "about a minute; reload this page when it is back."), "ok"),
        "webhook_rotated": (("Secret replaced. Copy the new secret into the "
                             "connected service now; events using the old one "
                             "are no longer accepted."), "ok"),
        "webhook_kept_secret": (("Could not replace that secret from this "
                                 "page. Open a session and run "
                                 "`agent-box-webhook rotate SOURCE`."), "error"),
        "webhook_saved": ("Automatic session rule saved. Changes apply to the next event.", "ok"),
        "email_saved": ("Email address saved and reception enabled.", "ok"),
        "email_disabled": ("Email reception disabled. The handler remains for already accepted mail.", "ok"),
        "webhook_invalid": (("Could not save the rule. Check its topic, name, profile and event predicate. "
                             "Rule names must be unique within a topic."), "error"),
        "webhook_deleted": ("Event rule deleted. The change applies to the next event.", "ok"),
        "webhook_forgotten": ("Event notification rules cleared for this session.", "ok"),
        "webhook_kept": ("Could not delete that event rule. It may already be gone.", "error"),
        "password_changed": ("Password changed. Sign in with your new password.", "ok"),
        "connect_started": ("Sign-in started \u2014 follow the steps under Connections.", "ok"),
        "connect_cancelled": ("Sign-in cancelled.", "ok"),
        "connect_code": ("Code sent \u2014 waiting for the sign-in to finish.", "ok"),
        "connect_logout": (("Connection removed from this box. Restart any running "
                            "sessions that were using it."), "ok"),
        "profile_saved": ("Profile saved. Sessions started from now on use it.", "ok"),
        "profile_deleted": (("Profile deleted. Sessions already running keep "
                             "their current settings."), "ok"),
        "profile_default_set": (("Default profile set. New sessions start with "
                                 "it preselected."), "ok"),
        "profile_default_cleared": (("No default profile. New sessions ask "
                                     "which profile to start."), "ok"),
        "profile_key_saved": (("Setting added to the profile. Sessions on it pick "
                               "it up at their next start."), "ok"),
        "profile_key_deleted": (("Setting removed from the profile. Sessions on it "
                                 "drop it at their next start."), "ok"),
        "profile_secret_saved": (("Secret saved for the profile. Its value is "
                                  "hidden; tools can use it from now on."), "ok"),
        "profile_secret_deleted": (("Secret removed from the profile. Its name "
                                    "stays reserved."), "ok"),
    }

    def _portal_handoff(self, form):
        """Trade a portal handover token for a box session (issue #541).

        The one UNAUTHENTICATED route this daemon serves, and the only POST
        that skips _same_origin: it is cross-site BY DESIGN — the portal
        posts it — so the CSRF guard would refuse exactly the request the
        route exists for. What replaces the guard is that the token is the
        whole credential: single-use, signed, expiring in a minute, and
        carrying no authority the box does not already grant that project.
        A forced post can therefore land a victim in a project the attacker
        already holds, which is visible on the page and gains the attacker
        nothing, but it can never reach a project they do not.

        The wire contract is docs/portal-handoff.md.
        """
        token = form.get("token", [""])[0]
        try:
            claims = portal_claims(token)
        except ValueError:
            # A verdict on the token: refused below with the one message.
            claims = None
        except Exception:
            # NOT a verdict — something inside verification broke (an
            # unreadable cache, a key openssl cannot load, a fetch raising
            # something urllib does not document). Fail CLOSED and say the
            # same thing, because on an unauthenticated route a 500 plus a
            # journal traceback is strictly worse: it tells the caller more
            # and the operator less. The traceback is still logged by the
            # server's own handler if it reaches there; here the operator
            # gets a line naming the route.
            sys.stderr.write(
                "agent-box-settings: portal handover verification failed "
                "unexpectedly; refusing\n")
            claims = None
        if claims is None:
            # Deliberately one message for every failure. The caller here is
            # unauthenticated, so naming the field that failed would let it
            # tune a token against the box one check at a time.
            self._send_html(
                "<h1>401</h1><p>This sign-in link is not valid. "
                "Open your box from the portal again.</p>", status=401)
            return
        # Authorization, which the signature is NOT: the token names a
        # portal USER, never a box (#541), so being correctly signed says
        # only that the portal issued it. Whether this linux user answers to
        # that portal user is a local question, answered from provisioning.
        #
        # It authorizes rather than selects: the route is /<user>/auth/handoff
        # and each user's daemon serves its own, so the URL has already named
        # the linux user before any claim is read. That is what lets `project`
        # be optional without becoming ambiguous.
        if claims["sub"] != portal_user_current():
            self._send_html(
                "<h1>403</h1><p>This box does not host that account.</p>",
                status=403)
            return
        # A box that declares a project demands a matching claim. Absent
        # PORTAL_PROJECT the claim is ignored entirely — the MVP portal does
        # not mint one, and `portalUser` alone is already a specific account,
        # so it is the whole boundary there.
        if PORTAL_PROJECT and claims.get("project") != PORTAL_PROJECT:
            self._send_html(
                "<h1>403</h1><p>This box does not host that project.</p>",
                status=403)
            return
        # Replay last, so a token that would have been refused anyway does
        # not burn its id — otherwise a spent-id store fills up with ids
        # from tokens that never had a session coming.
        if not portal_spend_jti(claims["jti"], int(claims["exp"])):
            self._send_html(
                "<h1>401</h1><p>This sign-in link was already used. "
                "Open your box from the portal again.</p>", status=401)
            return
        portal_prune()
        value = portal_session_new(claims)
        self.send_response(303)
        self.send_header("Location", TERM_HOME)
        # SameSite=Lax, like the basic-auth cookie. The
        # navigation right after this response is initiated CROSS-SITE, by
        # the portal that posted here, and a Strict cookie is withheld on
        # exactly that navigation — the user would land back on a
        # basic-auth prompt and the handover would look like it did
        # nothing. Lax is sent on top-level navigations, which is what this
        # is. Max-Age is the browser's hint only: portal_session_ok decides
        # expiry from the stored record. The __Host- prefix, Path=/, Secure,
        # and NO Domain attribute make this cookie host-only. Never add
        # Domain: sibling boxes commonly share ip.sslip.io or
        # ip.domainstation.com.
        self.send_header(
            "Set-Cookie",
            "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Lax"
            % (portal_cookie_name(), value, SESSION_TTL))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _portal_user_transfer(self):
        """POST /<user>/auth/portal-user -- compare-and-swap the portal
        identity this linux user answers to (issue #774).

        Authenticated by a portal-signed management token in the
        Authorization header, under its own audience and action claim --
        never by the session cookie, the web password, or a handover
        token, all of which are bearer credentials for the CURRENT
        identity rather than for changing it. The request body carries no
        authority: every fact this operation acts on (from, to, its own
        idempotency key) comes out of the verified token, so nothing a
        caller puts in the body -- forged or not -- can change what this
        does. It is read and discarded only to keep the connection
        well-behaved.

        One message for every authentication failure, as in
        _portal_handoff and for the same reason: the caller here presents
        its own credential rather than riding a browser's, but it is still
        a caller that must not be able to tune a token against the box one
        check at a time.
        """
        declared = int(self.headers.get("Content-Length", "0") or "0")
        if declared > TOKEN_MAX_BYTES:
            if declared <= HANDOFF_DRAIN_MAX_BYTES:
                self.rfile.read(declared)
            else:
                self.close_connection = True
            self._send_json({"ok": False, "reason": "too large"}, status=413)
            return
        if declared:
            self.rfile.read(declared)
        if not portal_configured():
            self._send_json({"ok": False, "reason": "not found"}, status=404)
            return
        scheme, _, token = self.headers.get(
            "Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            self._send_json(
                {"ok": False, "reason": "unauthorized"}, status=401)
            return
        try:
            claims = portal_admin_claims(token)
        except ValueError:
            self._send_json(
                {"ok": False, "reason": "unauthorized"}, status=401)
            return
        from_sub = claims["from"]
        to_sub = claims["to"]
        request_id = claims["requestId"]
        if from_sub == to_sub:
            self._send_json(
                {"ok": False, "reason": "from and to must differ"},
                status=400)
            return
        try:
            with portal_identity_lock():
                record = portal_identity_read()
                if record is None:
                    # Present but unreadable: refuse rather than guess.
                    self._send_json(
                        {"ok": False, "reason": "identity unavailable"},
                        status=503)
                    return
                current_sub = record.get("sub") or PORTAL_USER
                if (current_sub == to_sub
                        and record.get("requestId") == request_id):
                    # Idempotent retry of a transfer already completed --
                    # including one retried after a crash between the
                    # revoke below and this response, which is exactly
                    # when a caller that got no answer would retry.
                    if not portal_transfer_marked(request_id, int(claims["exp"])):
                        self._send_json({"ok": False, "reason": "incomplete"}, status=503)
                        return
                    self._send_json({"ok": True}, status=200)
                    return
                # A token whose transfer already happened is spent, even
                # when the identity has since come back to its `from`
                # (X->Y, Y->X, replay of the first): compare-and-swap
                # alone cannot see that ABA.
                if os.path.exists(portal_record_path(
                        "transfer-spent", request_id)):
                    self._send_json(
                        {"ok": False, "reason": "conflict"}, status=409)
                    return
                if current_sub != from_sub:
                    self._send_json(
                        {"ok": False, "reason": "conflict"}, status=409)
                    return
                # Revoke BEFORE the mapping is published: a crash in
                # between leaves the mapping still `from`, so a retry of
                # this same request re-enters this branch and finishes the
                # revoke, rather than a crash AFTER the swap leaving some
                # of `from`'s sessions live under an identity that can no
                # longer mint new ones but never had its old ones cut off.
                portal_revoke_sessions(from_sub)
                # The box changes hands: the previous owner's passkeys
                # must not open it (issue #999). The passkey lock is held
                # from clearing the store to publishing the new identity,
                # so enrollment cannot slip in between: options issued
                # before it fail the epoch check, and options asked for
                # meanwhile wait and are then issued for the new owner.
                with passkey_lock():
                    passkey_bump_epoch_locked(clear=True)
                    if passkey_revoke_sessions(None) is None:
                        raise PasskeyUnavailable("could not end every passkey session")
                    portal_identity_write(to_sub, request_id)
                # Marked AFTER the write: a crash between the two leaves
                # the idempotent branch above to finish the mark on retry,
                # where marking first would strand that retry on 409.
                # A marker that could not be written is not a success: the
                # identity IS published, so the retry repairs the marker.
                if not portal_transfer_marked(request_id, int(claims["exp"])):
                    self._send_json({"ok": False, "reason": "incomplete"}, status=503)
                    return
        except PortalTransferBusy:
            self._send_json({"ok": False, "reason": "busy"}, status=503)
            return
        except PasskeyError:
            # Old passkeys could not be cleared: nothing was published, so
            # the same request can be retried.
            self._send_json({"ok": False, "reason": "busy"}, status=503)
            return
        # Non-secret context only: never the bearer token, never a session
        # value (see portal_session_new / portal_record_path for why those
        # are never logged either).
        sys.stderr.write(
            "agent-box-settings: portal-user transfer %s -> %s "
            "(request %s)\n" % (from_sub, to_sub, request_id))
        self._send_json({"ok": True}, status=200)

    def _portal_verify(self):
        """Answer caddy's forward_auth subrequest for a session cookie.

        204 admits the original request. Anything else refuses it, and
        caddy passes this exact response back to the browser — which is
        what the refusal below is shaped for.

        A bare 401 would WEDGE the browser. caddy routes a request here
        only because it carries a session cookie, and an expired cookie is
        still a cookie: the browser would keep sending it, keep landing on
        this branch, and keep being refused with nothing to act on — no
        prompt, no link, no way back to a box it can still legitimately
        reach with a password. So a refusal does two things at once:
        clears the dead cookie, and asks for basic auth. The next request
        carries no session cookie, falls through to the basic-auth branch,
        and the operator is simply asked to sign in.

        Nothing is disclosed either way. A caller learns whether the
        HttpOnly cookie it already holds is live, which any other route
        would have told it too.
        """
        # Each session record is judged by its own kind: a portal one only
        # while handover is provisioned, a passkey one (issue #999) only
        # while its passkey exists.
        if portal_session_ok(
                portal_cookie_value(self.headers.get("Cookie", ""))):
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = AUTH_REQUIRED_BODY.encode("utf-8")
        self.send_response(401)
        # Max-Age=0 with the same Path and flags the cookie was set with,
        # which is what a browser needs to actually drop it.
        self.send_header(
            "Set-Cookie",
            "%s=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
            % portal_cookie_name())
        # The realm caddy's own basic_auth uses for this user, so the
        # prompt the browser raises is the box's usual one. A browser
        # (it sends Sec-Fetch-Mode) is NOT challenged here: a navigation
        # gets the sign-in page below, and a sub-request (script, fetch,
        # WebSocket) must never raise a password prompt of its own, which
        # is what made the prompt reappear on nested pages. The cookie is
        # cleared, so reloading or following the passkey link signs in.
        if not self.headers.get("Sec-Fetch-Mode"):
            self.send_header(
                "WWW-Authenticate",
                'Basic realm="%s"' % os.environ.get(
                    "AGENT_BOX_SETTINGS_USER", "agent"))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _note_sections(self):
        """Record, for this request's thread, which page regions the client
        will keep (SECTIONS_HEADER). render_page() reads it, so the many
        POST error paths that answer with a re-rendered page honour it too
        without each passing it along."""
        _request_local.sections = parse_sections(
            self.headers.get(SECTIONS_HEADER))
        _request_local.timings = []
        _request_local.started = time.monotonic()
        # Whether caddy admitted this request on a session cookie (a portal
        # handover or a passkey) rather than the password (issue #999).
        cookie = portal_cookie_value(self.headers.get("Cookie", ""))
        _request_local.session_cookie = bool(cookie)
        _request_local.session_value = cookie
        _request_local.host = self.headers.get("Host", "")

    def do_GET(self):
        self._note_sections()
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        # The receiver page is intentionally reachable without the box's web
        # password. Its fragment capability is not present in this request;
        # only the TUS API calls below carry it, and Caddy forward-authenticates
        # those before forwarding a body. _verify is that internal subrequest.
        if parsed.path.rstrip("/") == RECEIVE_BASE + "/_verify":
            self._receive_verify()
            return
        receive_match = RECEIVE_PAGE_RE.fullmatch(parsed.path)
        if receive_match:
            if not parsed.path.endswith("/"):
                self._redirect(page=parsed.path + "/")
            else:
                self._receive_page(receive_match.group(1))
            return
        # Portal handover (issue #541), routed first and outside the BASE
        # tree: caddy sends the forward_auth subrequest here for every
        # request that carries a session cookie, so it must not depend on
        # HOME mode, on BASE, or on anything the page renders.
        if parsed.path.rstrip("/") == TERM_BASE + "/auth/verify":
            self._portal_verify()
            return
        if parsed.path.rstrip("/") == TERM_BASE + "/auth/passkey":
            # The passkey sign-in page (issue #999), unauthenticated.
            if not parsed.path.endswith("/"):
                self._redirect(page=parsed.path + "/" + (
                    "?" + parsed.query if parsed.query else ""))
            else:
                self._passkey_login_page(params)
            return
        if parsed.path.rstrip("/") == TERM_BASE + "/auth/handoff":
            # POST-only by contract: a token in a query string lands in the
            # access log, the browser history and any outbound Referer, and
            # the flow never needs it there.
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # The file drop (issues #132, #630), routed here with the portal
        # verify above and outside the BASE tree: caddy proxies
        # /<user>/downloads/* to this daemon rather than serving the
        # directory itself, because a site root is not a filesystem
        # sandbox and caddy followed a symlink out of one under an
        # identity that can read every user's drop. Resolution happens in
        # dl_open, which is where the confinement lives.
        if parsed.path == DL_BASE or parsed.path.startswith(DL_BASE + "/"):
            self._send_drop(parsed.path[len(DL_BASE):])
            return
        # Working-directory autocomplete (issue #131): the add-session
        # form asks the daemon to list one directory level at a time,
        # so the browser never sees the filesystem — only the confined
        # child names for the level being typed. GET-only, read-only,
        # no state change (so no CSRF concern); auth is Caddy's job for
        # the whole vhost. Handled before the BASE routing below since
        # in HOME mode SESS_BASE is "" and this path is not under BASE.
        if parsed.path.rstrip("/") == SESS_BASE + "/sessions/dirs":
            abs_dir = resolve_browse_dir(params.get("path", [""])[0])
            if abs_dir is None:
                self._send_json({"ok": False, "dirs": []})
            else:
                self._send_json({"ok": True, "dirs": list_subdirs(abs_dir)})
            return
        # Live session feed: routed here for the same reasons as the
        # picker above (SESS_BASE is "" in HOME mode, so this path is not
        # under BASE; GET-only and read-only, so no CSRF concern — and it
        # discloses nothing but a digest). ?poll=1 answers with the same
        # fingerprint as a one-shot JSON reply, for a client that could
        # not establish the stream.
        # Transcript download (issue #248): routed here with the two above
        # for the same reasons — GET-only and read-only, so no CSRF concern,
        # and in HOME mode SESS_BASE is "" so the path is not under BASE.
        if parsed.path.rstrip("/") == SESS_BASE + "/sessions/transcript":
            self._send_transcript((params.get("name", [""])[0]).strip())
            return
        if parsed.path.rstrip("/") == SESS_BASE + "/sessions/list":
            # Session metadata as JSON for a portal (issue #787).
            try:
                self._send_json(session_list_payload())
            except (SessionCapacityError, RegistryUnreadable) as exc:
                self._send_json({"ok": False, "reason": str(exc)}, status=503)
            return
        if parsed.path.rstrip("/") == SESS_BASE + "/sessions/events":
            if params.get("poll"):
                self._send_json({"fp": session_fingerprint()})
            else:
                self._send_events(parse_topics(params.get("topics", [""])[0]))
            return
        if parsed.path == CHAT_BASE or parsed.path.startswith(CHAT_BASE + "/"):
            self._chat_get(parsed.path, params)
            return
        message = ""
        kind = "ok"
        if "ok" in params:
            message, kind = self.OK_MESSAGES.get(params["ok"][0], ("", "ok"))
        if HOME and parsed.path == "/":
            # The vhost root picks a USER. With one terminal user — the norm
            # — there is nothing to pick, so it lands in that user's space,
            # carrying the query so an old /?tab=<session> bookmark still
            # opens on its tab.
            if len(WEB_USERS) > 1:
                self._send_html(render_users())
                return
            self._redirect(query=parsed.query, page=TERM_HOME)
            return
        if parsed.path.rstrip("/") == TERM_BASE:
            # This user's own landing page — EVERY user's, not just the one
            # whose daemon also serves the vhost root: /<user>/ is theirs,
            # and the workspace's forms and feed already address SESS_BASE,
            # which for a non-primary user is their own settings base. Before
            # this, a second user's /<user>/ was their raw terminal.
            #
            # A box with no session has nothing to show a tab bar for, and
            # the thing its owner actually needs first is the settings page —
            # sign in, add a session — so that is where it lands until one
            # exists.
            if not [n for n in read_sessions() if SESSION_RE.match(n)]:
                self._redirect(page=BASE + "/")
                return
            # ?tab=<session> selects the rendered tab (also the no-JS
            # switching mechanism); anything invalid falls back to the
            # default selection inside render_home.
            tab = (params.get("tab", [""])[0]).strip()
            # ?view=grid lays every session out at once instead of one
            # terminal filling the page (also the no-JS way to switch, and
            # what makes the layout survive a reload). Anything else is the
            # tab layout, so a stale or hand-typed value degrades to the
            # default rather than to an error page.
            view = (params.get("view", [""])[0]).strip()
            self._send_html(render_home(
                message, tab if SESSION_RE.match(tab) else None, kind,
                view if view in VIEWS else "tabs"))
            return
        if not self._under_base(parsed.path):
            self._send_html("<h1>404</h1>", status=404)
            return
        if parsed.path.rstrip("/") == BASE + "/resources":
            self._send_json(resources_payload())
            return
        # Progress feed the page long-polls after a restart/update
        # (read-only, same auth block as the page it lives under).
        if parsed.path.rstrip("/") == BASE + "/status":
            self._send_json(status_payload())
            return
        # Guided sign-in state as JSON, for a client that would rather
        # poll one card than re-fetch the page (read-only: it reports
        # what the CLI and the pane say, and carries no secret — the
        # only pane text it can return is a redacted error line).
        # One source's HMAC secret, for the Webhook panel's Show/Copy
        # buttons (see webhook_secret()). GET, because it changes nothing
        # and a cross-site page cannot read this response: no CORS
        # headers, so the browser withholds the body even with the
        # operator's credentials attached. no-store comes from
        # _send_json, so it is never written to the browser's cache.
        if parsed.path.rstrip("/") == BASE + "/sk/keys":
            keys = sk_list()
            self._send_json({"ok": keys is not None, "keys": keys or []})
            return
        if parsed.path.rstrip("/") == BASE + "/sk/pending":
            reply = sk_control({"op": "pending"})
            if reply is None:
                reply = {"ok": True, "pending": [], "agent": False}
            else:
                reply["agent"] = True
            self._send_json(reply)
            return
        if parsed.path.rstrip("/") == BASE + "/oidc/pending":
            reply = oidc_call({"op": "oidc_pending"})
            if reply is None or not reply.get("ok"):
                # Feature off, or the broker is down: nothing to approve.
                reply = {"ok": True, "pending": [], "enabled": False}
            else:
                reply["enabled"] = True
            self._send_json(reply)
            return
        if parsed.path.rstrip("/") == BASE + "/oidc/windows":
            reply = oidc_call({"op": "oidc_windows"})
            self._send_json(reply if reply and reply.get("ok") else {"ok": True, "windows": []})
            return
        if parsed.path.rstrip("/") == BASE + "/webhooks/secret" and WEBHOOKS:
            source = (params.get("source", [""])[0]).strip()
            secret = webhook_secret(source) if SOURCE_RE.match(source or "") else ""
            if not secret:
                self._send_json({"ok": False}, status=404)
            else:
                self._send_json({"ok": True, "source": source, "secret": secret})
            return
        # Codex pairing state as JSON (issue #780): the manual code, whether
        # it was claimed, and the paired devices. The code is a credential
        # for this box's Codex, so it is only ever in this response (and
        # _send_json says no-store), never in a log or a file. 404 where the
        # Connections card for codex would not exist either.
        if parsed.path.rstrip("/") == BASE + "/codex/pairing":
            flow = connect_flow("codex")
            if flow is None:
                self._send_json({"ok": False}, status=404)
            else:
                self._send_json({"ok": True, "pairing": codex_pairing_state(flow)})
            return
        if parsed.path.rstrip("/") == BASE + "/connect":
            wanted = (params.get("flow", [""])[0]).strip()
            if not wanted:
                # Every card in one answer (issue #642). A portal renders four
                # cards and polls them together, so asking four times is four
                # round trips for one screen. The loop shares the env keys and
                # the single `tmux list-sessions` that connect_state would
                # otherwise repeat per card, so this is also the cheap
                # direction — and {BASE}/status's connect_fp still lets a
                # caller skip it entirely when nothing has moved.
                shared_keys = read_keys()
                shared_tmux = tmux_sessions()
                self._send_json({"ok": True, "flows": [
                    connect_state(flow, keys=shared_keys,
                                  tmux_state=shared_tmux)
                    for flow in connect_flows()
                ]})
                return
            flow = connect_flow(wanted)
            if flow is None:
                self._send_json({"ok": False}, status=404)
            else:
                self._send_json({"ok": True, "flow": connect_state(flow)})
            return
        # The env store's key NAMES, for a client that manages secrets from
        # somewhere other than this page (issue #642: Defang Station's portal
        # renders the Environment panel itself and drives this daemon).
        #
        # Names only. read_keys() is already exactly that list, and the same
        # rule the page has always followed applies here for the same reason:
        # this daemon must not be able to surface a stored secret, so there is
        # no route that returns a value and this is not the first one. The
        # write path (POST {BASE}/set) is where a value travels, in a body.
        #
        # Read-only, same auth block as the rest of the tree, and no CORS
        # headers — so a cross-site page cannot read the body even with the
        # operator's credentials attached, exactly as with the two routes
        # above.
        if parsed.path.rstrip("/") == BASE + "/env":
            self._send_json({"ok": True, "keys": read_keys()})
            return
        self._send_html(render_page(
            message, kind,
            prefer_connect_feedback=(params.get("ok", [""])[0]
                                     == "connect_started")))

    def do_HEAD(self):
        """HEAD on the file drop, which caddy's file_server used to answer
        (a client checking a size before pulling a multi-gigabyte
        artifact). Every other path keeps the 501 the base class has
        always answered with -- nothing else here has a HEAD to give."""
        parsed = urllib.parse.urlparse(self.path)
        receive_page_match = RECEIVE_PAGE_RE.fullmatch(parsed.path)
        if receive_page_match:
            self._receive_page(receive_page_match.group(1), send_body=False)
            return
        receive_match = RECEIVE_FILE_RE.fullmatch(parsed.path)
        if receive_match:
            self._receive_head(receive_match.group(1))
            return
        if parsed.path == DL_BASE or parsed.path.startswith(DL_BASE + "/"):
            self._send_drop(parsed.path[len(DL_BASE):], body=False)
            return
        self.send_error(501, "Unsupported method (HEAD)")

    def _passkey_body(self):
        """A bounded JSON object body, or None after answering."""
        try:
            declared = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            declared = -1
        if declared < 0 or declared > PASSKEY_BODY_MAX:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "too large"},
                            status=400 if declared < 0 else 413)
            return None
        try:
            doc = json.loads(self.rfile.read(declared) if declared else b"{}")
        except (ValueError, RecursionError):
            # The byte limit does not bound JSON nesting: a deeply nested
            # body can raise RecursionError, which is just another bad body.
            doc = None
        if not isinstance(doc, dict):
            self._send_json({"ok": False, "reason": "bad request"}, status=400)
            return None
        return doc

    def _passkey_login_page(self, query):
        """GET /<user>/auth/passkey/ -- unauthenticated, 404 until a passkey
        exists, so a box without one exposes no new page."""
        if not passkey_enabled():
            self._send_html("<h1>404</h1>", status=404)
            return
        if query.get("probe"):
            # The refusal pages ask only "is there a passkey?". Answer on
            # this origin: following the redirect below would make that
            # fetch cross-origin, which fails and hides the link.
            self.send_response(200)
            # Only a passkey enrolled on THIS name may start an automatic
            # redirect; sending a browser to another host is the visitor's
            # choice (the link), never something a refusal page does alone.
            if passkey_rp_id(self.headers.get("Host", "")) in [
                    c["rp_id"] for c in passkey_load()["credentials"]]:
                self.send_header("X-Passkey-Local", "1")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        next_path = passkey_next(query.get("next", [""])[0])
        creds = passkey_load()["credentials"]
        here = passkey_rp_id(self.headers.get("Host", ""))
        if here not in [c["rp_id"] for c in creds]:
            # Opened on a name no passkey was enrolled on (the box's own
            # name while the passkey belongs to a custom domain): continue
            # on the name that can use one.
            target = passkey_signin_host(creds)
            if target:
                self.send_response(302)
                self.send_header(
                    "Location", "https://%s%s/auth/passkey/?next=%s" % (
                        target, TERM_BASE, urllib.parse.quote(next_path, safe="/")))
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        nonce = secrets.token_urlsafe(18)
        data = passkey_page(nonce, next_path).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'nonce-%s'; style-src 'nonce-%s'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'" % (nonce, nonce))
        self.end_headers()
        self.wfile.write(data)

    def _passkey_public_post(self, action):
        """POST /<user>/auth/passkey/{options,login}: unauthenticated, but
        same-origin (the caller is the sign-in page or the chat app). One
        answer for every way a sign-in can fail, as on the handover route."""
        if not passkey_enabled():
            # Drain what the client declared, but only up to the same bound
            # as the enabled path: an unbounded read here would let a
            # stranger make the daemon buffer whatever length it claims.
            try:
                declared = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                declared = -1
            if 0 < declared <= PASSKEY_BODY_MAX:
                self.rfile.read(declared)
            elif declared != 0:
                self.close_connection = True
            self._send_json({"ok": False, "reason": "not found"}, status=404)
            return
        body = self._passkey_body()
        if body is None:
            return
        busy = {"ok": False, "reason": "the box could not complete that; try again"}
        if action == "options":
            try:
                self._send_json({"ok": True, "challenge": passkey_challenge_new("login")})
            except (PasskeyError, OSError) as exc:
                sys.stderr.write("agent-box-settings: passkey options failed: %s\n" % exc)
                self._send_json(busy, status=503)
            return
        if action != "login":
            self._send_json({"ok": False, "reason": "not found"}, status=404)
            return
        try:
            value = passkey_authenticate(body)
        except PasskeyUnavailable as exc:
            # A storage fault is not a verdict on the passkey: retryable.
            sys.stderr.write("agent-box-settings: passkey sign-in unavailable: %s\n" % exc)
            self._send_json(busy, status=503)
            return
        except PasskeyError as exc:
            sys.stderr.write("agent-box-settings: passkey sign-in refused: %s\n" % exc)
            self._send_json({"ok": False, "reason": "that passkey did not sign in"}, status=401)
            return
        except OSError as exc:
            sys.stderr.write("agent-box-settings: passkey sign-in io error: %s\n" % exc)
            self._send_json(busy, status=503)
            return
        except Exception:
            sys.stderr.write("agent-box-settings: passkey sign-in failed unexpectedly; refusing\n")
            self._send_json({"ok": False, "reason": "that passkey did not sign in"}, status=401)
            return
        with contextlib.suppress(OSError):
            portal_prune()
        data = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        # Same attributes as the handover's cookie: host-only (__Host-, no
        # Domain), HttpOnly, Secure, Lax. Max-Age is a hint; the record
        # decides expiry and removing the passkey ends the session.
        self.send_header(
            "Set-Cookie",
            "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Lax"
            % (portal_cookie_name(), value, PASSKEY_SESSION_TTL))
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _passkey_settings_post(self, action):
        """POST <base>/passkeys/{options,add,remove,signout}: authenticated
        (caddy) and same-origin (checked before this is called)."""
        if not WEB_SESSION_DIR:
            # No state directory to keep passkeys or sessions in; the
            # section is not rendered either. Never fall back to cwd.
            self._send_json({"ok": False, "reason": "passkeys are not available on this box"},
                            status=503)
            return
        body = self._passkey_body()
        if body is None:
            return
        session = portal_cookie_value(self.headers.get("Cookie", ""))
        if action == "signout":
            if session:
                try:
                    os.unlink(portal_record_path("sessions", session))
                except FileNotFoundError:
                    pass
                except OSError:
                    # Still live server-side: do not clear the cookie or
                    # claim success, so the user can retry.
                    self._send_json({"ok": False, "reason": "could not end the session; try again"},
                                    status=500)
                    return
            data = json.dumps({"ok": True, "next": TERM_HOME}).encode("utf-8")
            self.send_response(200)
            self.send_header(
                "Set-Cookie",
                "%s=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax" % portal_cookie_name())
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if action == "remove":
            try:
                ok = isinstance(body.get("id"), str) and passkey_remove(body["id"])
            except PasskeyError as exc:
                # "removed" tells the page to refresh: the credential may be
                # gone even though a session record could not be deleted.
                gone = isinstance(body.get("id"), str) and passkey_find(
                    passkey_load(), body["id"]) is None
                self._send_json({"ok": False, "reason": str(exc), "removed": gone}, status=503)
                return
            except OSError as exc:
                sys.stderr.write("agent-box-settings: passkey remove io error: %s\n" % exc)
                self._send_json({"ok": False, "reason": "the box could not complete that; "
                                 "try again"}, status=503)
                return
            self._send_json({"ok": ok} if ok else {"ok": False, "reason": "no such passkey"},
                            status=200 if ok else 404)
            return
        # Adding a passkey is a permanent way in, so it takes a fresh proof of
        # who you are. A request with no session cookie came in on the box
        # password, which caddy re-checks on these routes whatever cookie the
        # browser holds. A session (portal or passkey) must be young: a stolen
        # session cookie cannot be turned into a passkey once it has aged, and
        # an owner who lost the password can still add a passkey after signing
        # in again with the portal or an existing passkey.
        if session and not portal_session_fresh(session):
            self._send_json({"ok": False, "reason": "this sign-in is older than %d minutes: "
                             "sign out and sign in again (portal link or passkey) to add a "
                             "passkey" % (PASSKEY_ADD_FRESH // 60)}, status=403)
            return
        try:
            if action == "options":
                rp_id = passkey_rp_id(self.headers.get("Host", ""))
                if not rp_id:
                    raise PasskeyError("passkeys need the box's DNS name, not an IP address")
                # Refuse what the box already knows it will refuse (a bad
                # label, a full store) BEFORE the device makes a credential.
                doc = passkey_enroll_options(body.get("label"))
                self._send_json({
                    "ok": True,
                    "challenge": passkey_challenge_new(
                        passkey_register_purpose(doc["epoch"])),
                    "rp_id": rp_id, "user": doc["user"],
                    "name": os.environ.get("AGENT_BOX_SETTINGS_USER", "agent"),
                    "exclude": [c["id"] for c in doc["credentials"]]})
            elif action == "add":
                entry = passkey_register(body, self.headers.get("Host", ""), session)
                self._send_json({"ok": True, "id": entry["id"]})
            else:
                self._send_json({"ok": False, "reason": "not found"}, status=404)
        except PasskeyUnavailable as exc:
            self._send_json({"ok": False, "reason": str(exc)}, status=503)
        except PasskeyError as exc:
            self._send_json({"ok": False, "reason": str(exc)}, status=400)
        except OSError as exc:
            sys.stderr.write("agent-box-settings: passkey io error: %s\n" % exc)
            self._send_json({"ok": False, "reason": "the box could not complete that; "
                             "try again"}, status=503)

    def _oidc_post(self, path):
        """JSON routes for the cloud-access tap. Same-origin only; every field
        is passed on as a string and validated again by the broker."""
        try:
            declared = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            declared = -1
        if declared < 0 or declared > TOKEN_MAX_BYTES:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "too large"},
                            status=400 if declared < 0 else 413)
            return
        try:
            doc = json.loads(self.rfile.read(declared) if declared else b"")
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            self._send_json({"ok": False, "reason": "bad request"}, status=400)
            return
        if path.endswith("/deny"):
            message = {"op": "oidc_deny", "id": doc.get("id")}
        elif path.endswith("/revoke"):
            message = {"op": "oidc_revoke"}
            for field, name in (("target", "target"), ("profile", "forProfile")):
                if isinstance(doc.get(field), str):
                    message[name] = doc[field]
        else:
            message = {"op": "oidc_answer"}
            for field in OIDC_APPROVAL_FIELDS:
                message[field] = doc.get(field)
        reply = oidc_call(message)
        if reply is None:
            self._send_json({"ok": False, "reason": "broker unavailable"}, status=503)
            return
        ok = bool(reply.get("ok"))
        self._send_json({"ok": ok, "reason": "" if ok else str(reply.get("error") or "refused")},
                        status=200 if ok else 400)

    def _sk_post(self, path):
        """JSON routes for security keys (issue #1117). Same-origin only."""
        try:
            declared = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            declared = -1
        if declared < 0 or declared > TOKEN_MAX_BYTES:
            # Unframed or oversized: answer without reading and close, so a
            # negative length cannot make the read wait for EOF.
            self.close_connection = True
            self._send_json({"ok": False, "reason": "too large"},
                            status=400 if declared < 0 else 413)
            return
        try:
            doc = json.loads(self.rfile.read(declared) if declared else b"")
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            self._send_json({"ok": False, "reason": "bad request"}, status=400)
            return
        if path.endswith("/enroll"):
            message = {"op": "enroll"}
            for field in ("credential_id", "spki", "rp_id", "label"):
                message[field] = doc.get(field)
            reply = sk_control(message)
            if reply is None:
                self._send_json({"ok": False, "reason": "agent unavailable"},
                                status=503)
            elif not reply.get("ok"):
                self._send_json({"ok": False, "reason": str(
                    reply.get("reason") or "failed")}, status=400)
            else:
                self._send_json({"ok": True, "authorized_key": reply.get(
                    "authorized_key", "")})
        elif path.endswith("/delete"):
            reply = sk_control({"op": "delete", "id": doc.get("id")})
            ok = bool(reply and reply.get("ok"))
            self._send_json({"ok": ok}, status=200 if ok else 404)
        else:
            message = {"op": "answer", "id": doc.get("id")}
            if doc.get("deny"):
                message["deny"] = True
            else:
                for field in ("authenticator_data", "client_data_json",
                              "signature"):
                    message[field] = doc.get(field)
            reply = sk_control(message)
            if reply is None:
                # Not a refusal: the answer never reached the agent, so the
                # browser must not treat the request as handled.
                self._send_json({"ok": False, "reason": "agent unavailable"},
                                status=503)
                return
            ok = bool(reply.get("ok"))
            self._send_json({"ok": ok}, status=200 if ok else 404)

    def _read_form(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = -1
        if length < 0:
            # Unframed: read nothing (a negative length would wait for EOF)
            # and close, so the response still goes out.
            self.close_connection = True
            return urllib.parse.parse_qs("")
        # errors="replace": the refusal of a cross-site POST drains its body
        # through here, and a chat upload's body is binary, not UTF-8.
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        return urllib.parse.parse_qs(raw)

    def _same_origin(self):
        """Reject cross-site state-changing POSTs (issue #117).

        Every POST route here mutates state (secrets, sessions, the
        box update). Auth alone does not stop CSRF: the __Host- cookie
        is SameSite=Lax (which withholds it from cross-site POSTs), but the
        basic-auth fallback has no SameSite equivalent, and browsers
        reattach cached basic credentials to cross-site requests. A lured,
        basic-authenticated operator could be forced to inject a GH_TOKEN
        via /set.

        Browsers always send Sec-Fetch-Site; a genuine form post from
        our own page is "same-origin". Anything a browser labels
        cross-site or same-site (sibling *.sslip.io hosts are
        same-site but different owners) is refused. Older browsers
        that omit Sec-Fetch-Site still send Origin, which we compare
        against the target Host (Caddy forwards both unchanged). A
        request with neither header is not a browser navigation and
        carries no ambient victim credentials (curl, the e2e harness),
        so it is allowed."""
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            return site == "same-origin"
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            return origin in ("https://" + host, "http://" + host)
        return True

    def _sess_page(self, form):
        """Where a /sessions/* POST redirects back to: the settings
        page when the form carried back=settings (the session manager
        section lives there for every user now), else SESS_PAGE (the
        HOME workspace's own add form)."""
        back = form.get("back", [""])[0]
        if back == "settings":
            return BASE + "/"
        # back=workspace names /<user>/ for EVERY user, which SESS_PAGE only
        # resolves to for the primary one (for a second web user it is that
        # user's settings page). The workspace's own forms carry it, so a
        # Start pressed in a pane comes back to the pane.
        if back == "workspace":
            return TERM_HOME
        return SESS_PAGE

    def do_POST(self):
        """Validate and apply a settings-page form submission."""
        self._note_sections()
        # Malformed framing never reaches an action: a bad Content-Length
        # used to raise here, and quietly treating it as an empty body would
        # let an authenticated POST to /restart run with no form at all.
        try:
            framed = int(self.headers.get("Content-Length", "0") or "0") >= 0
        except ValueError:
            framed = False
        if not framed:
            self.close_connection = True
            self._send_json({"ok": False, "reason": "bad request"},
                            status=400)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        receive_match = RECEIVE_CREATE_RE.fullmatch(parsed.path)
        if receive_match:
            self._receive_create(receive_match.group(1))
            return
        # Portal handover (issue #541), ahead of the CSRF guard because it
        # is cross-site by design — see _portal_handoff for why that is
        # safe here and nowhere else on this daemon. The route does not
        # exist at all unless the box was provisioned for handover, so an
        # unprovisioned box exposes no unauthenticated endpoint.
        if path == TERM_BASE + "/auth/handoff":
            if not portal_handoff_enabled():
                self._read_form()
                self._send_html("<h1>404</h1>", status=404)
                return
            # Bounded BEFORE the body is read, which is the only point at
            # which it helps: _read_form allocates Content-Length in one go.
            declared = int(self.headers.get("Content-Length", "0") or "0")
            if declared > TOKEN_MAX_BYTES:
                if declared <= HANDOFF_DRAIN_MAX_BYTES:
                    self.rfile.read(declared)
                else:
                    # Genuinely huge: draining it is the same unbounded
                    # read this whole branch exists to avoid, so the
                    # connection closes with the body unread instead.
                    self.close_connection = True
                self._send_html(
                    "<h1>413</h1><p>Handover token too large.</p>",
                    status=413)
                return
            self._portal_handoff(self._read_form())
            return
        # portalUser compare-and-swap (issue #774), ahead of the CSRF guard
        # for the same reason as the handoff route above: the caller here
        # is a control plane presenting its own bearer token, never a
        # browser carrying this daemon's cookie, so there is no ambient
        # credential for a cross-site request to ride on.
        if path == TERM_BASE + "/auth/portal-user":
            self._portal_user_transfer()
            return
        if not self._same_origin():
            # Drain the request body BEFORE answering: replying 403 and
            # closing with unread body bytes in flight races the reverse
            # proxy's write — caddy sees EPIPE on the socket and turns
            # the 403 into a 502 (intermittent; caught by the settings-page
            # VM test under concurrent-CI load, PR #152).
            self._read_form()
            self._send_html(
                "<h1>403</h1><p>Cross-site request blocked.</p>",
                status=403,
            )
            return
        if path.startswith(CHAT_API):
            self._chat_post(path[len(CHAT_API):])
            return
        if path in (BASE + "/sk/enroll", BASE + "/sk/delete",
                    BASE + "/sk/answer"):
            self._sk_post(path)
            return
        if path in (BASE + "/oidc/answer", BASE + "/oidc/deny", BASE + "/oidc/revoke"):
            self._oidc_post(path)
            return
        # Passkeys (issue #999). The sign-in pair is unauthenticated at
        # caddy, and is still same-origin: only its own page calls it.
        if path.startswith(TERM_BASE + "/auth/passkey/"):
            self._passkey_public_post(path[len(TERM_BASE + "/auth/passkey/"):])
            return
        if path.startswith(BASE + "/passkeys/"):
            self._passkey_settings_post(path[len(BASE + "/passkeys/"):])
            return
        form = self._read_form()
        if path == BASE + "/password" and PASSWORD_CMD:
            previous = form.get("previous_password", [""])[0]
            new = form.get("new_password", [""])[0]
            confirm = form.get("confirm_password", [""])[0]
            if new != confirm:
                self._send_html(
                    render_page("New password and confirmation do not match.",
                                kind="error"),
                    status=400,
                )
                return
            if not valid_password(new):
                self._send_html(
                    render_page("New password must be 16–64 characters and "
                                "cannot contain a line break.", kind="error"),
                    status=400,
                )
                return
            if new == previous:
                self._send_html(
                    render_page("New password must differ from the current password.",
                                kind="error"),
                    status=400,
                )
                return
            result = change_password(previous, new)
            if result == 2:
                self._send_html(
                    render_page("Current password is incorrect.", kind="error"),
                    status=403,
                )
                return
            if result in (0, PASSWORD_REPLACED_RELOAD_FAILED):
                # The password WAS replaced (success, or Caddy's reload then
                # failed). Passkey sessions do not depend on the cookie
                # secret, so cut them off either way (issue #999). The epoch
                # bump is the revocation: it also covers a sign-in that was
                # mid-flight and any record the scan cannot read. A failure
                # to run the helper at all (5) replaced nothing and signs
                # nobody out.
                try:
                    passkey_bump_epoch()
                    swept = passkey_revoke_sessions(None)
                except PasskeyError:
                    swept = None
                if swept is None:
                    self._send_html(
                        render_page("Password changed, but a passkey session could not "
                                    "be ended. Change the password again.", kind="error"),
                        status=500,
                    )
                    return
            if result != 0:
                self._send_html(
                    render_page("Could not update the password. Try again or "
                                "check the settings service journal.", kind="error"),
                    status=500,
                )
                return
            # "Signed out on every device" covers passkey sign-ins too; the
            # passkeys themselves stay, and sign in again (issue #999).
            self._redirect("ok=password_changed")
        elif path == BASE + "/set":
            key = (form.get("key", [""])[0]).strip()
            # A textarea posts its newlines as CRLF (HTML forms, RFC 1866).
            # Normalize here, so what a session reads back is what was
            # pasted rather than the same text with stray carriage returns.
            value = form.get("value", [""])[0].replace("\r\n", "\n").replace("\r", "\n")
            if not KEY_RE.match(key):
                self._send_html(
                    render_page("Invalid key name. Use letters, digits and "
                                "underscores; do not start with a digit.", kind="error"),
                    status=400,
                )
                return
            # The store refuses a value that holds a NUL (lib/envstore.py: no
            # environment variable can carry one, and NUL frames the argument
            # vectors this file feeds). A form cannot TYPE one, but a POST can
            # carry one, and a 400 saying so beats a traceback in the journal
            # and a 500 on the page.
            try:
                set_key(key, value)
            except EnvStoreError as exc:
                self._send_html(
                    render_page("Could not save that secret — %s." % exc, kind="error"),
                    status=400,
                )
                return
            self._redirect("ok=saved")
        elif path in (BASE + "/codex/pairing/start",
                      BASE + "/codex/pairing/cancel",
                      BASE + "/codex/devices/revoke"):
            # Codex pairing from a portal (issue #780). Same admission as
            # /connect, and the same answer shape: 303 on success so the
            # caller re-reads the GET, a short free-text reason otherwise.
            flow = connect_flow("codex")
            if flow is None or not flow["bin"]:
                self._send_json({"ok": False, "error": "Codex is not installed."},
                                status=404 if flow is None else 409)
                return
            if path.endswith("/pairing/cancel"):
                codex_pairing_cancel()
                self._redirect()
                return
            if path.endswith("/pairing/start"):
                code, text = codex_pairing_start(flow)
            else:
                client_id = (form.get("client_id", [""])[0]).strip()
                if not CODEX_CLIENT_ID_RE.match(client_id):
                    self._send_json({"ok": False, "error": "No such device."},
                                    status=404)
                    return
                code, text = codex_device_revoke(flow, client_id)
            if code == 303:
                self._redirect()
            else:
                self._send_json({"ok": False, "error": text}, status=code)
        elif path.startswith(BASE + "/connect/"):
            # Guided sign-in (issues #207, #208, #313). All three verbs
            # act on ONE tmux session per flow and store nothing here, so
            # a repeat POST (double click, stale tab) is harmless: start
            # returns the flow already in flight, cancel kills a session
            # that may already be gone.
            action = path[len(BASE + "/connect/"):]
            flow = connect_flow((form.get("flow", [""])[0]).strip())
            if flow is None or action not in (
                    "start", "code", "cancel", "configure", "logout"):
                self._send_html("<h1>404</h1>", status=404)
                return
            if action == "logout":
                error = connect_logout(flow)
                if error:
                    self._send_html(render_page(error, kind="error"), status=409)
                    return
                self._redirect("ok=connect_logout")
                return
            if action == "configure":
                if flow["id"] == "defang":
                    workspace = form.get("workspace", [""])[0].strip()
                    refused = set_defang_workspace(flow, workspace)
                    if refused is not None:
                        status, message = refused
                        self._send_html(
                            render_page(message, kind="error"), status=status)
                        return
                    self._redirect("ok=defang_workspace_saved")
                    return
                if flow["id"] != "whatsapp":
                    self._send_html("<h1>404</h1>", status=404)
                    return
                profile = form.get("profile", [""])[0].strip()
                if profile and (profile == "default"
                                or not PROFILE_NAME_RE.fullmatch(profile)
                                or profile not in read_profiles()):
                    self._send_html(render_page("Choose an existing WhatsApp profile.",
                                                kind="error"), status=400)
                    return
                if whatsapp_profile(profile) is None:
                    self._send_html(render_page("Could not save the WhatsApp profile.",
                                                kind="error"), status=503)
                    return
                self._redirect("ok=whatsapp_profile_saved")
                return
            if action == "start":
                if flow["id"] == "whatsapp":
                    raw_phone = form.get("phone", [""])[0].strip()
                    raw_country = form.get("phone_country", [""])[0].strip()
                    phone = ""
                    # The country field is prefilled with +1, so a blank
                    # number beside it means "use the saved number" when one
                    # exists (issue #1161).
                    saved_phone = re.sub(
                        r"\D", "", as_dict(load(ENV_FILE)).get("LOCAL_WHATSAPP_PHONE", ""))
                    if not raw_phone and 7 <= len(saved_phone) <= 15:
                        raw_country = ""
                    if raw_country or raw_phone:
                        # Safari can replace a full +1 contact value with its
                        # national form even though autocomplete="tel" means
                        # the full international number. The settings form
                        # therefore uses separate standard country/national
                        # controls. Keep accepting a lone full `phone` value
                        # for Station and older clients, but never infer a
                        # missing country (issue #820).
                        combined = raw_phone
                        if raw_country:
                            if (not raw_phone
                                    or not re.fullmatch(r"\+[0-9]{1,3}", raw_country)
                                    or not re.fullmatch(r"[0-9 ().-]+", raw_phone)):
                                combined = ""
                            else:
                                combined = raw_country + " " + raw_phone
                        phone = re.sub(r"[ ()+.-]", "", combined)
                        # ASCII only: \D would keep Unicode digits the bridge
                        # drops.
                        if not (combined.startswith("+")
                                and re.fullmatch(r"\+[0-9 ().-]+", combined)
                                and phone.isascii() and phone.isdigit()
                                and 7 <= len(phone) <= 15):
                            self._send_html(render_page(
                                "Enter a valid country calling code and WhatsApp number.",
                                kind="error"), status=400)
                            return
                    profile = form.get("profile", [""])[0].strip()
                    if profile and (profile == "default"
                                    or not PROFILE_NAME_RE.fullmatch(profile)
                                    or profile not in read_profiles()):
                        self._send_html(render_page("Choose an existing WhatsApp profile.",
                                                    kind="error"), status=400)
                        return
                    if phone:
                        try:
                            set_key("LOCAL_WHATSAPP_PHONE", phone)
                        except EnvStoreError as exc:
                            self._send_html(render_page(str(exc), kind="error"), status=400)
                            return
                    if whatsapp_profile(profile) is None:
                        self._send_html(render_page("Could not save the WhatsApp profile.",
                                                    kind="error"), status=503)
                        return
                result = connect_start(flow)
                # A start that could not begin has something to say, and
                # the card is rebuilt from the pane on the next GET — so
                # say it here rather than redirecting into a page that no
                # longer remembers the attempt.
                if result["state"] == "failed" and result["error"]:
                    self._send_html(
                        render_page(result["error"], kind="error"), status=409)
                    return
                self._redirect("ok=connect_started")
            elif action == "cancel":
                connect_cancel(flow["id"])
                self._redirect("ok=connect_cancelled")
            else:
                code = form.get("code", [""])[0].strip()
                if not CONNECT_CODE_OK.match(code):
                    self._send_html(
                        render_page("That does not look like a sign-in code. "
                                    "Copy the whole value the sign-in page "
                                    "shows, with no spaces.", kind="error"),
                        status=400,
                    )
                    return
                connect_send_code(flow, code)
                self._redirect("ok=connect_code")
        elif path.startswith(BASE + "/profiles/"):
            # Agent profiles (#321, step 5). Four verbs on one runtime
            # directory; none of them touches a running session, which is why
            # every message below says "from now on" rather than "applied".
            action = path[len(BASE + "/profiles/"):]
            name = (form.get("name", [""])[0]).strip()
            if action not in ("set", "delete", "setkey", "delkey", "default",
                              "setsecret", "delsecret"):
                self._send_html("<h1>404</h1>", status=404)
                return
            if not PROFILE_NAME_RE.fullmatch(name):
                self._send_html(
                    render_page("Invalid profile name. Use letters, digits, "
                                "'_' and '-', at most 64 characters.", kind="error"),
                    status=400,
                )
                return
            if action == "delete":
                profile_remove(name)
                self._redirect("ok=profile_deleted")
                return
            if action == "default":
                on = form.get("on", ["1"])[0] != "0"
                if on:
                    if name not in read_profiles():
                        self._send_html(
                            render_page("No profile named '%s' \u2014 it may "
                                        "have just been deleted." % name,
                                        kind="error"),
                            status=404)
                        return
                    set_default_profile(name)
                    self._redirect("ok=profile_default_set")
                else:
                    # Only clear the default this row showed: a stale tab
                    # must not unset a default somebody moved elsewhere.
                    clear_default_profile(name)
                    self._redirect("ok=profile_default_cleared")
                return
            if action in ("setsecret", "delsecret"):
                key = (form.get("key", [""])[0]).strip()
                profiles_now = read_profiles()
                if name not in profiles_now:
                    self._send_html(
                        render_page("No profile named '%s' \u2014 it may have "
                                    "just been deleted." % name, kind="error"),
                        status=404)
                    return
                if not secrets_enabled():
                    self._send_html(
                        render_page("This box has no secret broker, so there "
                                    "is nowhere to keep a secret.", kind="error"),
                        status=400)
                    return
                # A secret name is the broker's own namespace, not an
                # environment name: a launch option's name (MODEL) is a valid
                # secret, which the custody CLI accepts too.
                if not KEY_RE.match(key):
                    self._send_html(
                        render_page("Invalid secret name. Use letters, digits "
                                    "and underscores; do not start with a "
                                    "digit.", kind="error"), status=400)
                    return
                if action == "delsecret":
                    ok, answer = secret_call(name, "remove", key)
                    if not ok:
                        self._send_html(render_page(answer, kind="error"), status=400)
                        return
                    self._redirect("ok=profile_secret_deleted")
                    return
                # A name is ONE class per profile. The assistant is started
                # with every harness setting, and env-exec then strips every
                # broker name from that environment, so a name in both would
                # leave the harness setting silently unset.
                if key in profiles_now[name]["env"]:
                    self._send_html(
                        render_page("%s is already a harness setting of "
                                    "profile %s, which the assistant can read. "
                                    "Remove it there first, or pick another "
                                    "name." % (key, name), kind="error"),
                        status=400)
                    return
                value = form.get("value", [""])[0]
                value = value.replace("\r\n", "\n").replace("\r", "\n")
                ok, answer = secret_call(name, "set", key, value)
                if not ok:
                    self._send_html(render_page(answer, kind="error"), status=400)
                    return
                self._redirect("ok=profile_secret_saved")
                return
            if action == "delkey":
                key = (form.get("key", [""])[0]).strip()
                # A reserved key is launch config and is cleared by saving the
                # form with that field blank; letting this route drop one too
                # would give the same state two doors and no reason to prefer
                # either.
                # Only on a profile that EXISTS. update() writes the file
                # whether or not the load found one, so deleting a key from a
                # profile that is gone would have created an empty one — with
                # just the header, no harness — and then listed it in the
                # panel and the picker. A stale tab whose profile was deleted
                # in another one reaches exactly this path.
                if KEY_RE.match(key) and key not in PROFILE_RESERVED:
                    # must_exist, checked INSIDE the lock: update() writes
                    # the file whether or not the load found one, so removing
                    # a key from a profile that is gone would create an empty
                    # one — header only, no harness — and the panel and the
                    # picker would then offer it. A stale tab whose profile
                    # was deleted in another one reaches exactly this path.
                    profile_write(name, [], drop=[key], must_exist=True)
                self._redirect("ok=profile_key_deleted")
                return
            if action == "setkey":
                key = (form.get("key", [""])[0]).strip()
                value = form.get("value", [""])[0]
                value = value.replace("\r\n", "\n").replace("\r", "\n")
                message = (profile_env_key_error(key)
                           or harness_key_taken_by_secret(name, key))
                if message:
                    self._send_html(render_page(message, kind="error"), status=400)
                    return
                # Same must_exist guard as delkey, for the same stale-tab
                # reason: this form only ever appears inside an existing
                # profile's fold, so reaching it for a profile that is gone
                # means the page is out of date — and resurrecting it here,
                # with one env key and no launch config, is not what either
                # the operator or the form asked for. Creating a profile is
                # /profiles/set's job.
                try:
                    written = profile_write(name, [(key, value)],
                                            must_exist=True)
                except EnvStoreError as exc:
                    self._send_html(
                        render_page("Could not save that key \u2014 %s." % exc,
                                    kind="error"),
                        status=400)
                    return
                if not written:
                    self._send_html(
                        render_page("No profile named '%s' — it may have "
                                    "just been deleted." % name, kind="error"),
                        status=404)
                    return
                self._redirect("ok=profile_key_saved")
                return
            # set: the launch config, as a whole. A blank field DROPS its key
            # rather than storing an empty value, so the form shows the whole
            # truth about a profile — an empty MODEL that is present in the
            # file would resolve to `--model ''` and start nothing.
            assignments, drop = [], []
            for key in PROFILE_RESERVED:
                value = form.get(key, [""])[0].replace("\r\n", "\n").replace("\r", "\n")
                if key != "SYSTEM_PROMPT":
                    value = value.strip()
                if value:
                    assignments.append((key, value))
                else:
                    drop.append(key)
            if (name.endswith("-daemon") and name[:-len("-daemon")] in AGENTS
                    and not os.path.lexists(profile_path(name))):
                # Reserved: `agent-box-session add --profile` resolves these
                # itself (issue #942), so a file by that name is shadowed.
                self._send_html(
                    render_page("'%s' is reserved for the daemon "
                                "pseudo-profile. Pick another name." % name,
                                kind="error"),
                    status=400)
                return
            harness = dict(assignments).get("HARNESS", "")
            # Required, not optional (issue #493): there is no box-wide
            # default harness left to fall back to, and the resolver refuses
            # a profile that names none. Caught here so the answer is a
            # sentence on the page rather than a profile that saves fine and
            # then fails to start.
            if not harness:
                self._send_html(
                    render_page("Pick an assistant for that profile \u2014 a "
                                "profile is an assistant plus the settings "
                                "that go with it, so it needs one. "
                                "Available: " + ", ".join(PROFILE_AGENTS),
                                kind="error"),
                    status=400)
                return
            if harness not in PROFILE_AGENTS:
                # "shell" lands here on purpose: it is a session kind, not a
                # worker, so it has no model, effort or prompt to configure.
                self._send_html(
                    render_page("Unknown assistant. Available: "
                                + ", ".join(PROFILE_AGENTS), kind="error"),
                    status=400)
                return
            # Indexed names keep each key paired with its value even when a
            # blank form field is omitted by parse_qs. Validate every row
            # before writing anything, so a bad later row cannot partly save.
            pairs = [(form.get("key", [""])[0], form.get("value", [""])[0])]
            indices = set()
            for field in form:
                match = re.fullmatch(r"env_(?:key|value)_([0-9]+)", field)
                if match:
                    indices.add(match.group(1))
            for index in sorted(indices, key=int):
                pairs.append((form.get("env_key_" + index, [""])[0],
                              form.get("env_value_" + index, [""])[0]))
            seen = set()
            for raw_key, env_value in pairs:
                env_key = raw_key.strip()
                if not env_key:
                    if env_value:
                        self._send_html(render_page(
                            "Enter a name for each environment setting value.",
                            kind="error"), status=400)
                        return
                    continue
                message = (profile_env_key_error(env_key)
                           or harness_key_taken_by_secret(name, env_key))
                if not message and env_key in seen:
                    message = "Each environment setting must have a different name."
                if message:
                    self._send_html(render_page(message, kind="error"), status=400)
                    return
                seen.add(env_key)
                assignments.append((env_key, env_value.replace("\r\n", "\n").replace("\r", "\n")))
            # Secrets for tools, from the Add profile form: validated with the
            # rest so a bad row saves nothing, written to the broker once the
            # profile file exists.
            new_secrets = []
            secret_indices = set()
            for field in form:
                match = re.fullmatch(r"secret_(?:key|value)_([0-9]+)", field)
                if match:
                    secret_indices.add(match.group(1))
            existing_env = (read_profiles().get(name) or {}).get("env", {})
            secret_seen = set()
            for index in sorted(secret_indices, key=int):
                secret_key = form.get("secret_key_" + index, [""])[0].strip()
                secret_value = form.get("secret_value_" + index, [""])[0]
                if not secret_key:
                    if secret_value:
                        self._send_html(render_page(
                            "Enter a name for each secret value.",
                            kind="error"), status=400)
                        return
                    continue
                message = None
                if not secrets_enabled():
                    message = ("This box has no secret broker, so there is "
                               "nowhere to keep a secret.")
                elif not KEY_RE.match(secret_key):
                    message = ("Invalid secret name. Use letters, digits and "
                               "underscores; do not start with a digit.")
                elif secret_key in secret_seen:
                    message = "Each secret must have a different name."
                elif secret_key in seen or secret_key in existing_env:
                    message = ("%s is also a harness setting of profile %s. A "
                               "name can be a secret or a harness setting, "
                               "not both." % (secret_key, name))
                if message:
                    self._send_html(render_page(message, kind="error"), status=400)
                    return
                secret_value = secret_value.replace("\r\n", "\n").replace("\r", "\n")
                # The broker's own limits (secret-protocol.py), checked here so
                # a bad row cannot leave the profile half saved.
                if len(secret_key) > 64:
                    message = "A secret name is at most 64 characters."
                elif (not secret_value or "\0" in secret_value
                        or len(secret_value.encode("utf-8")) > 32 * 1024):
                    message = ("The value of secret %s must be text, not "
                               "empty, at most 32 KiB." % secret_key)
                if message:
                    self._send_html(render_page(message, kind="error"), status=400)
                    return
                secret_seen.add(secret_key)
                new_secrets.append((secret_key, secret_value))
            try:
                profile_write(name, assignments, drop=drop)
            except EnvStoreError as exc:
                self._send_html(
                    render_page("Could not save that profile \u2014 %s." % exc,
                                kind="error"),
                    status=400)
                return
            for secret_key, secret_value in new_secrets:
                ok, answer = secret_call(name, "set", secret_key, secret_value)
                if not ok:
                    self._send_html(render_page(
                        "Profile saved, but secret %s was not: %s"
                        % (secret_key, answer), kind="error"), status=400)
                    return
            # The resolver has the last word on what this profile actually
            # starts, so a key its harness cannot use is reported HERE and not
            # at the next session start (codex has no --append-system-prompt).
            resolved = profile_launch(name)
            warnings = (resolved or {}).get("warnings") or []
            if warnings:
                # render_msg escapes the banner text itself, so this stays
                # plain: escaping here would show the entities.
                self._send_html(render_page(
                    "Profile saved, with a warning: " + " ".join(warnings),
                    kind="warn"))
                return
            self._redirect("ok=profile_saved")
        elif path == BASE + "/delete":
            key = (form.get("key", [""])[0]).strip()
            if KEY_RE.match(key):
                delete_key(key)
            self._redirect("ok=deleted")
        elif path == SESS_BASE + "/sessions/add":
            back_page = self._sess_page(form)
            # Error pages re-render the page the form came from - see
            # _registry_busy for why the test is TERM_HOME and not
            # (HOME and SESS_PAGE).
            render = render_home if back_page == TERM_HOME else render_page
            # The profile is the whole answer now (issue #493): the row has
            # no assistant <select> beside it any more, and there is no
            # box-wide default assistant left to fall back to. So the
            # assistant comes from the profile, and a request naming neither
            # is refused rather than guessed at.
            #
            # The old rule - "the profile's harness WINS over the select on
            # its left" - existed because a <select> always posts a value,
            # so the form could not tell "chose claude" from "left it
            # alone". Deleting the select deletes the ambiguity with it.
            # `agent-box-session add --profile P --harness H` is still the way
            # to say the other thing from a shell.
            profile = (form.get("profile", [""])[0]).strip()
            agent = (form.get("agent", [""])[0]).strip()
            # Captured before profile is cleared below: these pseudo-profiles
            # select a server program instead of one profile's worker TUI.
            codex_daemon = profile in (CODEX_DAEMON_PSEUDO_PROFILE,
                                       CODEX_RC_PSEUDO_PROFILE)
            claude_daemon = profile in (CLAUDE_DAEMON_PSEUDO_PROFILE,
                                        CLAUDE_RC_PSEUDO_PROFILE)
            if profile == SHELL_PSEUDO_PROFILE:
                # The one entry that is not a profile file: a bare shell has
                # no model, reasoning level or instructions to carry.
                agent, profile = "shell", ""
            elif codex_daemon:
                # Also not a profile file: the daemon has no model, effort
                # or profile of its own, since the paired client decides
                # those once it connects.
                agent, profile = "codex", ""
            elif claude_daemon:
                # Claude's foreground server likewise owns app-created
                # conversations rather than one profile's worker settings.
                agent, profile = "claude", ""
            elif profile:
                agent = ""      # resolved from the profile below
            elif not agent:
                # The FORM always sends a profile now, so this is a request
                # made some other way. It used to fall through to the box
                # default; there is none, so it is refused rather than
                # guessed at.
                self._send_html(
                    render("Pick a profile for that session \u2014 it is "
                           "what decides which assistant runs, and how.",
                           kind="error"),
                    status=400,
                )
                return
            # An explicit assistant with no profile is still allowed, which
            # is what `agent-box-session add --harness H` does from a shell.
            # The row no longer offers it (issue #493), but the route is not
            # the row: removing the picker's ambiguity is not a reason to
            # take a capability away from everything else that posts here.
            if agent and agent not in AGENTS:
                self._send_html(
                    render("Unknown assistant. Available: " + ", ".join(AGENTS),
                           kind="error"),
                    status=400,
                )
                return
            pargs = []
            if profile and not PROFILE_BIN:
                # Said plainly, because the two are fixed differently: this
                # one is a restart of the settings daemon, not a hunt for a
                # profile that is sitting right there in the list.
                self._send_html(
                    render("Profiles are temporarily unavailable. Restart "
                           "agent-box and try again.", kind="error"),
                    status=503,
                )
                return
            if profile:
                if not PROFILE_NAME_RE.fullmatch(profile):
                    self._send_html(
                        render("Invalid profile name.", kind="error"), status=400)
                    return
                # Resolved by agent-box-profile, the one place the mapping
                # from profile keys to harness arguments lives (#337) — and
                # resolved HERE, at create time, so a later edit to the
                # profile does not change what a running session was started
                # with (the rule webhook.hookSessionArgs already states).
                # No override is passed any more (issue #493). There used
                # to be one: the row's assistant <select> was handed to the
                # resolver when the profile named no harness of its own,
                # because otherwise a profile carrying only MODEL/EFFORT
                # resolved to the box default and neither the profile nor
                # the operator decided which assistant ran. Both halves of
                # that are gone - the select, and the box default - and a
                # profile that names no harness is now refused by the
                # resolver itself rather than quietly resolved.
                resolved = profile_launch(profile)
                if resolved is None:
                    self._send_html(
                        render("Could not load profile '%s'. It may have "
                               "just been deleted." % profile, kind="error"),
                        status=400,
                    )
                    return
                agent = resolved.get("harness") or ""
                if agent not in AGENTS:
                    self._send_html(
                        render("Profile '%s' uses an assistant that is not "
                               "available. Choose one of: %s"
                               % (profile, ", ".join(AGENTS)), kind="error"),
                        status=400,
                    )
                    return
                pargs = [str(a) for a in (resolved.get("args") or [])]
            # Working directory (issue #131): the field defaults to
            # "~" (home); resolve_session_cwd stores that as None (the
            # supervisor's default) and any other path as an absolute
            # directory it has confirmed exists inside HOME.
            try:
                cwd = resolve_session_cwd(form.get("cwd", [""])[0])
            except ValueError as exc:
                self._send_html(render(str(exc), kind="error"), status=400)
                return
            # Optional kickoff prompt (first spawn only; the supervisor
            # clears it and resumes on later respawns). boxSessionId is
            # left null so the supervisor mints a real UUID at spawn — and
            # keeps it in its own state file from then on, these two fields
            # being the migration copy it stops writing next release
            # (issue #282).
            # Browsers submit textarea line endings as CRLF; normalize them
            # before this value reaches the agent as one argv element.
            prompt = form.get("prompt", [""])[0].replace("\r\n", "\n")
            prompt = prompt.replace("\r", "\n").strip()
            if claude_daemon and prompt:
                self._send_html(
                    render("Claude daemon mode cannot target one kickoff "
                           "prompt; start the conversation from the Claude app.",
                           kind="error"), status=400)
                return
            if (claude_daemon
                    and form.get("whatsapp", [""])[0] == "on"):
                self._send_html(
                    render("WhatsApp cannot target a Claude daemon's "
                           "app-created conversations.", kind="error"),
                    status=400)
                return
            # Read, name and write as one step (issue #254): the uniqueness
            # gen_session_name promises comes from the dict it was handed, so
            # a concurrent add — from another browser tab, this daemon's own
            # second thread, or the CLI — could pick the same free name, and
            # the later rename would drop the earlier session outright.
            try:
                with sessions_lock():
                    sessions, version = load_sessions()
                    # The name is always auto-derived: there is no name field
                    # in the form. From the PROFILE when one was given (it is the
                    # more specific worker identity; see gen_session_name), else
                    # the agent. Users rarely care what a session is called
                    # (rename at runtime via /rename), so autogen spares them
                    # inventing one AND guarantees a unique key, so no collision
                    # or accidental-overwrite (issue 100) is possible.
                    name = gen_session_name(profile or agent, sessions, cwd)
                    sessions[name] = {
                        "agent": agent,
                        "skipPermissions": True,
                        # The pseudo-profiles select servers explicitly. A
                        # real Codex profile opens its TUI; a real Claude
                        # profile preserves the older additive RC flag.
                        "remoteControl": (codex_daemon or claude_daemon
                                          or agent not in ("codex", "agy")),
                        "remoteControlDaemon": codex_daemon or claude_daemon,
                        # Compatibility for releases before issue #915.
                        "remoteControlServer": claude_daemon,
                        "whatsapp": (form.get("whatsapp", [""])[0] == "on"
                                     and agent in ("claude", "codex")),
                        "remoteControlName": None,
                        "workingDirectory": cwd,
                        "extraArgs": pargs,
                        # The NAME, not just the resolved arguments: the spawn
                        # wrapper re-reads it at every start to apply the
                        # profile's environment, so a rotated token in a profile
                        # reaches this session on its next restart while the
                        # arguments above stay as they were created.
                        "profile": profile or None,
                        "initialPrompt": prompt or None,
                        "resumePrompt": None,
                        "boxSessionId": None,
                        "hasRun": False,
                        "origin": "user",
                        "createdAt": int(time.time()),
                    }
                    write_sessions(sessions, version)
            except SessionCapacityError as exc:
                self._send_html(render(str(exc), kind="error"), status=503)
                return
            except RegistryBusy as exc:
                # Nothing was read, so there is nothing to say about the
                # file itself: another writer holds it, and the answer is
                # "press it again" (issue #633).
                self._registry_busy("add", exc, back_page)
                return
            except RegistryUnreadable as exc:
                # Refuse rather than republish (issue #279). Without this the
                # write below carried the empty dict read_sessions used to
                # return for a corrupt file, so adding one session deleted
                # every other one. The supervisor moves the bad file aside
                # within a tick or two, so the answer is "try again", not
                # "open a shell".
                self._registry_refusal("add", exc, back_page)
                return
            # On the workspace, land on the new session's tab (gen_session_name
            # returns a SESSION_RE-shaped name, so it is URL-safe as-is).
            query = "ok=session_added"
            if back_page == TERM_HOME:
                query += "&tab=" + name
            self._redirect(query, back_page)
        elif path == SESS_BASE + "/sessions/whatsapp":
            name = (form.get("name", [""])[0]).strip()
            state = form.get("state", [""])[0]
            if not SESSION_RE.match(name) or state not in ("on", "off"):
                self._send_html(render_page("Invalid WhatsApp session setting.",
                                            kind="error"), status=400)
                return
            try:
                with sessions_lock():
                    sessions, version = load_sessions()
                    entry = sessions.get(name)
                    if not isinstance(entry, dict):
                        self._send_html(render_page("Session no longer exists.",
                                                    kind="error"), status=404)
                        return
                    if state == "on" and entry.get("agent") not in ("claude", "codex"):
                        self._send_html(render_page("WhatsApp supports Claude and Codex sessions.",
                                                    kind="error"), status=400)
                        return
                    if (state == "on" and entry.get("agent") == "claude"
                            and session_is_daemon(entry)):
                        self._send_html(
                            render_page(
                                "WhatsApp cannot target a Claude daemon's "
                                "app-created conversations.",
                                kind="error"),
                            status=400)
                        return
                    if state == "on":
                        for other in sessions.values():
                            if isinstance(other, dict):
                                other["whatsapp"] = False
                    entry["whatsapp"] = state == "on"
                    write_sessions(sessions, version)
            except RegistryBusy as exc:
                self._registry_busy("change WhatsApp setting", exc, self._sess_page(form))
                return
            except RegistryUnreadable as exc:
                self._registry_refusal("change WhatsApp setting", exc, self._sess_page(form))
                return
            self._redirect("ok=whatsapp_saved", self._sess_page(form))
        elif path == SESS_BASE + "/sessions/delete":
            name = (form.get("name", [""])[0]).strip()
            if SESSION_RE.match(name):
                # Under the lock, so the delete cannot be reverted by another
                # writer that read this file before it (issue #254) — a
                # resurrected entry is a session the supervisor starts and no
                # delete path knows about. The kill stays OUTSIDE: tmux is not
                # this file, and nothing may hold the lock across a subprocess.
                known = True
                try:
                    with sessions_lock():
                        sessions, version = load_sessions()
                        known = sessions.pop(name, None) is not None
                        write_sessions(sessions, version)
                except RegistryBusy as exc:
                    self._registry_busy("delete", exc, self._sess_page(form))
                    return
                except RegistryUnreadable as exc:
                    # A delete against a registry we could not read used to
                    # publish an empty one: the named session went, and so did
                    # every other (issue #279).
                    self._registry_refusal("delete", exc, self._sess_page(form))
                    return
                if not known and self._wants_json():
                    # A portal asked to delete something we do not list: say
                    # so without touching a tmux session that merely shares
                    # the name. The browser path keeps cleaning one up.
                    self._send_json({"ok": False, "reason": "No such session."},
                                    status=404)
                    return
                kill_session(name)
                # Delisted and killed, so its filter file routes nothing —
                # but it would go on claiming its topics against the standing
                # watches until something removes it (#229).
                prune_filter(name)
                # Same for the supervisor's record of what this session was
                # last launched with: an OPTIMISATION only (the supervisor
                # sweeps the directory against the registry every tick,
                # because no delete path is guaranteed to run), but it closes
                # the window in which a re-used name inherits the dead
                # session's launch id — and with it its transcript (#282).
                state_path = session_state_path(name)
                if state_path:
                    try:
                        os.remove(state_path)
                    except OSError:
                        pass
            elif self._wants_json():
                self._send_json({"ok": False, "reason": "No such session."},
                                status=404)
                return
            self._redirect("ok=session_deleted", self._sess_page(form))
        elif path == SESS_BASE + "/sessions/stop":
            # The web twin of `agent-box-session stop` (issue #787): park the
            # session so it frees its slot and keeps its entry. Flag first,
            # then kill, so the supervisor's post-spawn re-check sees a spawn
            # that raced the kill (session-cli.sh, issue #167).
            name = (form.get("name", [""])[0]).strip()
            try:
                with sessions_lock():
                    sessions, version = load_sessions()
                    entry = sessions.get(name) if SESSION_RE.match(name) else None
                    # Existence and flag in one step, and no stub entry for a
                    # name that is not there (issue #254).
                    if isinstance(entry, dict):
                        entry["stopped"] = True
                        entry.pop("hibernatedAt", None)
                        entry.pop("hibernationGeneration", None)
                        write_sessions(sessions, version)
            except RegistryBusy as exc:
                self._registry_busy("stop", exc, self._sess_page(form))
                return
            except RegistryUnreadable as exc:
                self._registry_refusal("stop", exc, self._sess_page(form))
                return
            if not isinstance(entry, dict):
                self._sess_error(form, "No such session.", 404)
                return
            if not kill_session(name):
                self._sess_error(form, "Could not stop session.", 500)
                return
            self._redirect("ok=session_stopped", self._sess_page(form))
        elif path == SESS_BASE + "/sessions/restart":
            name = (form.get("name", [""])[0]).strip()
            # The row calls this route Start on a stopped session, so say
            # back what was actually done rather than "restart" (#241).
            ok = "ok=session_restarted"
            if SESSION_RE.match(name):
                # Restart doubles as the revive verb for a stopped session
                # (clean agent exit or agent-box-session stop, issue #167):
                # the stopped flag is what keeps the supervisor away, so
                # clear it before the kill.
                # One flag on one entry, but the write publishes the WHOLE
                # document, so without the lock this Start reverted every field
                # another writer had changed since this read (issue #254):
                # pressing it while a sibling session was first-spawning put
                # back that session's hasRun=false and its already-consumed
                # initialPrompt, and the supervisor then re-fired the kickoff
                # prompt under a new id the next time that session died.
                try:
                    # Read before the lock (issue #748): capacity_check's
                    # tmux spawn must not run while holding sessions_lock(),
                    # or a slow/contended tmux starves every other writer
                    # waiting on the same lock. Paid even when the name turns
                    # out not to be a live entry below -- cheap next to a
                    # lock held across a tmux subprocess.
                    live = capacity_live_checked()
                    with sessions_lock():
                        sessions, version = load_sessions()
                        entry = sessions.get(name)
                        # isinstance, not `is not None`: load_sessions keeps an
                        # entry whose value is not an object rather than
                        # dropping it (see its docstring), so the .pop below
                        # has to ask rather than assume.
                        if isinstance(entry, dict):
                            capacity_check(sessions, [name], live=live)
                        elif self._wants_json():
                            self._send_json({"ok": False, "reason": "No such session."},
                                            status=404)
                            return
                        if isinstance(entry, dict):
                            changed = entry.pop("stopped", None) is not None
                            changed = entry.pop("hibernatedAt", None) is not None or changed
                            changed = (entry.pop("hibernationGeneration", None)
                                       is not None) or changed
                            if changed:
                                write_sessions(sessions, version)
                                ok = "ok=session_started"
                except SessionCapacityError as exc:
                    self._sess_error(form, str(exc), 503)
                    return
                except RegistryBusy as exc:
                    self._registry_busy("restart", exc, self._sess_page(form))
                    return
                except RegistryUnreadable as exc:
                    # Start is the button an operator presses when the box
                    # looks wrong, which is exactly when the registry might
                    # be the thing that is wrong (issue #279). Do not answer
                    # it by deleting the rest of the list.
                    self._registry_refusal("restart", exc, self._sess_page(form))
                    return
                kill_session(name)
            elif self._wants_json():
                self._send_json({"ok": False, "reason": "No such session."},
                                status=404)
                return
            back_page = self._sess_page(form)
            # On the workspace, land on the tab of the session just started —
            # the pane's own Start button posts here, and dropping the operator
            # back on some other tab hides the very thing they asked for.
            if back_page == TERM_HOME and SESSION_RE.match(name):
                ok += "&tab=" + name
            self._redirect(ok, back_page)
        elif path in (BASE + "/email/set", BASE + "/email/disable") and WEBHOOKS:
            operation = path.rsplit("/", 1)[1]
            args = [operation, form.get("address", [""])[0]]
            if operation == "set":
                args += ["--purpose", form.get("purpose", [""])[0],
                         "--profile", form.get("profile", [""])[0],
                         "--batch-seconds", form.get("batch_seconds", ["60"])[0]]
            try:
                result = email_cli(args)
                PROBES.forget("email")
                if result.returncode:
                    raise ValueError("Check the address, purpose, worker profile and batching window. "
                                     "Remove any older automatic rule for the same address first. "
                                     "If its handler could not be installed, reception has not been enabled.")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self._send_html(render_page("Could not update email address. " + str(error),
                                            kind="error"), status=400)
                return
            self._redirect("ok=email_saved" if operation == "set" else "ok=email_disabled")
        elif path == BASE + "/webhooks/save" and WEBHOOKS:
            ok = webhook_save(form)
            self._redirect("ok=webhook_saved" if ok else "ok=webhook_invalid")
        elif path == BASE + "/webhooks/unsubscribe" and WEBHOOKS:
            topic = (form.get("topic", [""])[0]).strip()
            key = (form.get("key", [""])[0]).strip()
            dispatch = bool(form.get("dispatch", [""])[0])
            watch_name = form.get("watch_name", [""])[0]
            if dispatch and topic.lower().startswith("email:") and watch_name == "email-address":
                self._redirect("ok=webhook_kept")
                return
            # The key names a filter file, so hold it to the shape the
            # supervisor mints: this user, and one of this user's own
            # sessions (or the bare user key, which only reads the shared
            # dispatch list).
            name = key[len(USER) + 1:] if key.startswith(USER + "-") else ""
            known = key == USER or (SESSION_RE.match(name) and name in read_sessions())
            if not (TOPIC_RE.fullmatch(topic) and known
                    and (not watch_name or WATCH_NAME_RE.fullmatch(watch_name))):
                self._redirect("ok=webhook_kept")
                return
            ok = webhook_unsubscribe(key, topic, dispatch, watch_name)
            self._redirect("ok=webhook_deleted" if ok else "ok=webhook_kept")
        elif path == BASE + "/webhooks/rotate" and WEBHOOKS:
            # Replace one source's secret. Other webhook writes go through
            # webhook.py's own CLI. Bounded by webhook_secret_path() to a
            # secret file inside the state dir belonging to a configured
            # source that setup itself created.
            source = (form.get("source", [""])[0]).strip()
            ok = webhook_rotate(source)
            self._redirect("ok=webhook_rotated" if ok else "ok=webhook_kept_secret")
        elif path == BASE + "/webhooks/forget" and WEBHOOKS:
            # Remove one session's whole filter file. Same bound as the
            # unsubscribe route: one of THIS user's own listed sessions,
            # so no invented name can reach a path outside them.
            name = (form.get("name", [""])[0]).strip()
            if not (SESSION_RE.match(name) and name in read_sessions()):
                self._redirect("ok=webhook_kept")
                return
            ok = prune_filter(name)
            self._redirect("ok=webhook_forgotten" if ok else "ok=webhook_kept")
        elif path == BASE + "/restart":
            # Full unit bounce (see restart_all): re-reads unit-level
            # EnvironmentFiles, which per-session restarts can't.
            restart_all()
            self._redirect("ok=restarted")
        elif path == BASE + "/domain" and SITES_DIR:
            if form.get("action", [""])[0] == "clear":
                message, kind = clear_custom_domain(
                    form.get("shown", [""])[0])
            else:
                message, kind = set_custom_domain(form.get("name", [""])[0])
            self._send_html(render_page(message, kind=kind),
                            status=200 if kind == "ok" else 400)
        elif path == BASE + "/update" and UPDATE_CMD:
            update_box()
            self._redirect("ok=update")
        elif path == BASE + "/reboot" and REBOOT_CMD:
            # Answer FIRST, then reboot. Every other action here can
            # respond afterwards because the daemon survives it; this one
            # is stopped by the shutdown it just asked for, so a response
            # written after the trigger races its own socket. Flushed
            # explicitly rather than trusting the handler to get another
            # turn — it may not.
            self._redirect("ok=rebooting")
            with contextlib.suppress(OSError):
                self.wfile.flush()
            reboot_box()
        else:
            self._send_html("<h1>404</h1>", status=404)

    def do_PATCH(self):
        """Apply one bounded TUS chunk to a temporary upload slot."""
        parsed = urllib.parse.urlparse(self.path)
        receive_match = RECEIVE_FILE_RE.fullmatch(parsed.path)
        if receive_match:
            self._receive_patch(receive_match.group(1))
            return
        self._receive_error(404, "No such upload resource.")

    def do_OPTIONS(self):
        """Advertise only the small TUS subset this receiver implements."""
        parsed = urllib.parse.urlparse(self.path)
        if (RECEIVE_CREATE_RE.fullmatch(parsed.path)
                or RECEIVE_FILE_RE.fullmatch(parsed.path)):
            self._send_empty(204, {
                "Tus-Version": "1.0.0",
                "Tus-Resumable": "1.0.0",
                "Tus-Extension": "creation,expiration",
                "Tus-Max-Size": 1 << 40,
            })
            return
        self._send_empty(404)

    def address_string(self):
        # AF_UNIX peers have no (host, port) client_address — the base class
        # would IndexError on the empty string it gets instead.
        if isinstance(self.client_address, tuple) and self.client_address:
            return super().address_string()
        return "unix"

    def log_message(self, fmt, *args):
        # Keep the journal quiet-ish; never log form bodies (would leak
        # secrets). Only method + path + status, which BaseHTTPRequestHandler
        # already restricts to.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


# Per the systemd socket-activation protocol, inherited listening sockets
# start at fd 3 (after stdin/stdout/stderr).
SD_LISTEN_FDS_START = 3


class SettingsHTTPServer(http.server.ThreadingHTTPServer):
    """Threaded daemon with deterministic upload-expiry cleanup."""

    def __init__(self, *args, **kwargs):
        self.receive_prune_at = 0
        super().__init__(*args, **kwargs)

    def service_actions(self):
        super().service_actions()
        now = time.monotonic()
        if now >= self.receive_prune_at:
            with contextlib.suppress(OSError):
                receive_prune()
            self.receive_prune_at = now + RECEIVE_PRUNE_INTERVAL_SECONDS


def make_server():
    if int(os.environ.get("LISTEN_FDS", "0") or "0") >= 1:
        # Socket-activated (the module's only mode, issue #49): adopt the
        # unix socket systemd pre-bound with 0660 <user>:caddy permissions.
        # bind_and_activate=False skips bind/listen; the placeholder address
        # is never bound.
        server = SettingsHTTPServer(
            ("127.0.0.1", 0), Handler, bind_and_activate=False
        )
        server.socket = socket.socket(fileno=SD_LISTEN_FDS_START)
        # server_bind() never ran; set the attributes it would have set.
        server.server_name = "agent-box-settings"
        server.server_port = 0
        return server
    # Dev fallback for LAN rigs / e2e runs outside the module.
    return SettingsHTTPServer(("127.0.0.1", PORT), Handler)


def warm_probes():
    """Fill the probe cache before anyone opens the page, so the first load
    after a restart or a box update does not pay for every fork. Best
    effort: a failure here is only a slower first page."""
    try:
        if WEBHOOKS and not webhook_unavailable():
            webhook_view()
        if WEBHOOKS and os.path.isfile(EMAIL_CONFIG):
            PROBES.get("email", email_list_files(), email_list_text)
        profiles = read_profiles()
        read_profile_secrets(profiles)
        render_model_hints(profiles)
        for name, entry in read_sessions().items():
            transcript_of(name, entry)
    except Exception as exc:  # noqa: BLE001 - never stop the daemon starting
        sys.stderr.write("settings: probe warm-up failed: %s\n" % exc)


def main():
    server = make_server()
    threading.Thread(target=warm_probes, name="probe-warm",
                     daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
