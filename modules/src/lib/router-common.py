# What the two message routers share (agent-box-whatsapp, which also serves the
# web chat, and agent-box-watch-route for standing-watch GitHub events).
#
# Both route a message to a session that already holds the topic, or start a
# new one. They differ in POLICY: which sessions are candidates, the prompt,
# and the trust of the bus source (`inbox` is owner-trusted, `routed` is not).
# That stays in each script. The MECHANISM below used to be written twice and
# had started to drift: loading the pinned router, reading the backend
# settings, finding a Codex thread, preparing the subscribe environment and
# reading a bus source's record. Every function takes what it needs as an
# argument and reads no module global, so splicing this file above a script
# cannot collide with its names. Prefix: rc_.

import importlib.util
import json
import os
import re
import subprocess


def rc_import_router(path):
    """Load local-router's one file from PATH as a module."""
    spec = importlib.util.spec_from_file_location("local_router", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rc_backend_setting():
    """(backend name, model) from AGENT_BOX_ROUTER_BACKEND / _MODEL.
    The name is lower-cased and defaults to "auto"; the model may be empty."""
    name = os.environ.get("AGENT_BOX_ROUTER_BACKEND", "auto").strip().lower() or "auto"
    return name, os.environ.get("AGENT_BOX_ROUTER_MODEL", "").strip()


def rc_codex_thread(threads_file, name):
    """The Codex thread id registered for session NAME, or None."""
    try:
        with open(threads_file) as handle:
            thread = json.load(handle)[name]["thread"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return thread if isinstance(thread, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", thread) else None


def rc_delivery_env(name, thread=None):
    """The environment `agent-box-webhook subscribe` runs in so the subscription
    belongs to session NAME (and to its Codex thread, when there is one)."""
    env = dict(os.environ, LOCAL_WEBHOOK_SESSION="%s-%s" % (os.environ.get("USER") or "", name))
    env.pop("LOCAL_WEBHOOK_CODEX_THREAD", None)
    if thread:
        env["LOCAL_WEBHOOK_CODEX_THREAD"] = thread
    return env


def rc_subscribe(webhook_bin, source, name, ttl_hours, note, env):
    """Renew SOURCE:NAME for the session. Raises CalledProcessError on failure."""
    return subprocess.run([webhook_bin, "subscribe", "%s:%s" % (source, name), "--ttl", str(ttl_hours),
                           "--note", note],
                          capture_output=True, text=True, timeout=60, check=True, env=env)


def rc_source_entry(sources_file, source):
    """The configured record of bus SOURCE in local-webhook's sources.json, or
    None. The caller decides what makes the record acceptable (trust, keyPath)."""
    try:
        with open(sources_file) as handle:
            entry = json.load(handle)["sources"][source]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return entry if isinstance(entry, dict) else None
