"""agent-box-chat: the web chat channel (the installable app at /<user>/settings/chat/).

The settings daemon accepts an owner message by appending it to the chat log
(lib/chat-store.py, spliced above this file) and answers 202 straight away.
Everything after that happens here, outside the web request:

  serve      the routing worker, run by the session supervisor beside the
             WhatsApp bridge. It hands each accepted message, oldest first and
             one at a time, to the SAME router the WhatsApp bridge uses
             (`agent-box-whatsapp route`, channel "web"), so both entry points
             share one set of routed sessions. A failed route is retried; a
             later message never overtakes an earlier one. Nothing is dropped
             unless the owner cancels it in the app, which is refused while a
             route is in flight (the worker claims the message first).
  reply ID   what the chosen session runs to answer message ID: the text (the
             remaining arguments, or stdin with "-" or none) is appended as an
             answer that quotes ID, and the open app shows it at once. Each
             `--file PATH` (up to 5, 10 MB each) attaches a file; with files
             and no text the answer is the files alone, except that .txt and
             .md files need a line of text: to send a file's content as the
             message, use `reply ID - < PATH`.
  ack ID     what the session runs when it starts on message ID.
  status     the log's counts, as JSON.

The session learns the exact `reply` and `ack` command lines from the message
itself (the router puts them in the kickoff prompt or the inbox delivery), so
no session needs to know this channel exists in advance.
"""

import fcntl
import json
import os
import shutil
import stat
import signal
import subprocess
import sys
import time

ROUTE_TIMEOUT = 180        # one model call plus, for a new topic, a session start
RETRY_AFTER = 30           # after a failed route, as the WhatsApp bridge does
RETRY_MAX = 120            # ...doubling while the same message keeps failing
ROUTER_INPUT = 300_000     # the router reads at most 400,000 characters of JSON
IDLE_TICK = 1.0
RECENT = 50                # answers handed to the router as history
CHAT_BIN = "agent-box-chat"
# Voice messages are turned into text on this box, with the same transcriber and
# the same defaults as the WhatsApp bridge (a multilingual model, language found
# by the model), because the router decides from words.
TRANSCRIBE_TIMEOUT = 600
TRANSCRIBE_MODEL = os.environ.get("AGENT_BOX_CHAT_TRANSCRIBE_MODEL", "").strip() or "base"
NO_SPEECH = "(no speech was recognised in this voice message)"
TRANSCRIPT_MAX = 20_000    # characters kept per message: the router request must stay under its limit
CUT_SHORT = "(the recording is longer than 15 minutes: only the start was transcribed)"
NOT_AUDIO = "(this file could not be read as audio, so it was not transcribed)"


def route_bin():
    configured = os.environ.get("AGENT_BOX_WHATSAPP_BIN", "").strip()
    if configured and os.path.isabs(configured) and os.access(configured, os.X_OK):
        return configured
    found = shutil.which("agent-box-whatsapp")
    if not found:
        raise ChatError("agent-box-whatsapp (the message router) is not on PATH")
    return found


def find(messages, mid):
    for message in messages:
        if message["id"] == mid:
            return message
    return None


def answer_parent(messages, mid):
    """The owner message an answer id belongs to (a quote of an answer routes
    like a quote of the question it answered)."""
    for message in messages:
        if any(a["id"] == mid for a in message.get("answers") or []):
            return message["id"]
    return None


def describe_files(files):
    """The attachments of a message as the one string the router request (and
    the session's prompt) carries, as the WhatsApp bridge does: each stored
    path with its display name, type and size."""
    parts = []
    for entry in files or []:
        if isinstance(entry, dict) and chat_valid_media(entry.get("id")):
            parts.append("%s (%s, %s, %d bytes)" % (
                os.path.join(chat_media_dir(), entry["id"]),
                chat_clean_name(entry.get("name")), entry.get("type") or "file", int(entry.get("size") or 0)))
    return "; ".join(parts)


def audio_files(message):
    return [e for e in message.get("files") or []
            if isinstance(e, dict) and chat_valid_media(e.get("id")) and e.get("type") in CHAT_AUDIO]


def transcribe(path):
    """The words in one audio file, from agent-box-transcribe in its own process
    group; raises ChatError when it fails for a reason that may pass (a busy
    box, a missing model). A recording it had to cut short keeps what was
    transcribed, marked so; a file that is not audio at all gives a marker, since
    waiting would never change that and later messages must not wait for it."""
    binary = os.environ.get("AGENT_BOX_TRANSCRIBE_BIN", "").strip() or shutil.which("agent-box-transcribe")
    if not binary:
        raise ChatError("agent-box-transcribe is not on PATH")
    proc = subprocess.Popen([binary, "--model", TRANSCRIBE_MODEL, "--lang", "auto", path],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=TRANSCRIBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise ChatError("transcription took longer than %d s" % TRANSCRIBE_TIMEOUT)
    if proc.returncode != 0:
        detail = (err or out or "").strip().splitlines()
        if "could not decode" in (err or ""):
            return NOT_AUDIO
        raise ChatError((detail[-1] if detail else "transcriber exit %d" % proc.returncode)[-300:])
    text = " ".join((out or "").split())
    if "WARNING: the audio is longer than" in (err or ""):
        text = (text + " " + CUT_SHORT).strip()
    return text


def transcribe_message(message):
    """Record what the voice message says, once, before routing. The text is
    written to the log, so a retry of a failed route never transcribes again.
    Several clips join in order. Returns the message with its transcript."""
    if "transcript" in message or not audio_files(message):
        return message
    texts = [transcribe(os.path.join(chat_media_dir(), entry["id"])) for entry in audio_files(message)]
    text = "\n".join(t for t in texts if t)
    if len(text) > TRANSCRIPT_MAX:
        text = text[:TRANSCRIPT_MAX] + " (transcript cut here: too long)"
    chat_append({"t": "transcript", "id": message["id"], "text": text})
    return dict(message, transcript=text)


def spoken_text(message):
    """The message text the router and the session get: what was typed, and the
    transcript marked as speech. What a clip says is the owner's own words, but
    it is data from a recogniser, so it is labelled and never trusted blindly."""
    if "transcript" not in message:
        return message["text"]
    spoken = "[voice message, transcribed on this box] " + (message["transcript"] or NO_SPEECH)
    return (message["text"] + "\n" + spoken) if message["text"] else spoken


def route_request(messages, message):
    quoted = message.get("re")
    if isinstance(quoted, str) and quoted.startswith("o"):
        # The parent was pinned when the message was accepted; the lookup is
        # only for messages accepted before that was recorded.
        quoted = message.get("rp") or answer_parent(messages, quoted)
    # The chat log records which session each routed message went to, and it
    # outlives the router's own state. Pass that session along, so a quote
    # still reaches its session when the router has forgotten the decision.
    parent = find(messages, quoted) if isinstance(quoted, str) else None
    quoted_session = parent.get("session") if parent and parent.get("state") == "routed" else None
    recent = []
    for earlier in messages:
        if earlier["id"] == message["id"]:
            break
        if earlier["state"] == "routed" and earlier.get("answers"):
            recent.append({"id": earlier["id"], "session": earlier["session"],
                           "reply": earlier["answers"][-1]["text"][:2000]})
    request = {
        "channel": "web",
        "message": {"id": message["id"], "text": spoken_text(message), "ts": message.get("at"),
                    "attachments": describe_files(message.get("files")),
                    "reply_to_message": quoted if isinstance(quoted, str) and quoted.startswith("w") else None,
                    "reply_to_session": quoted_session if isinstance(quoted_session, str) else None},
        "reply": "%s reply %s" % (CHAT_BIN, message["id"]),
        "ack": "%s ack %s" % (CHAT_BIN, message["id"]),
        "recent": recent[-RECENT:],
    }
    # Fit the serialized request (escapes included: it is sent as ASCII JSON)
    # under the router's input limit by dropping the oldest history first.
    while request["recent"] and len(json.dumps(request)) > ROUTER_INPUT:
        request["recent"] = request["recent"][len(request["recent"]) // 4 + 1:]
    return request


def run_route(request):
    """One route call in its own process group; (session, action) or raises
    ChatError with what went wrong."""
    proc = subprocess.Popen([route_bin(), "route"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(json.dumps(request), timeout=ROUTE_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise ChatError("the router took longer than %d s" % ROUTE_TIMEOUT)
    if proc.returncode != 0:
        detail = (err or out or "").strip().splitlines()
        message = detail[-1] if detail else "exit %d" % proc.returncode
        # The router is the WhatsApp CLI, shared with this chat. Its error
        # prefix would tell a PWA user about a WhatsApp problem.
        message = message.replace("agent-box-whatsapp: ", "message router: ", 1)
        raise ChatError(message[-300:])
    try:
        answer = json.loads(out)
    except ValueError:
        raise ChatError("the router answered something that is not JSON")
    session = answer.get("session") if isinstance(answer, dict) else None
    if not isinstance(session, str) or not session:
        raise ChatError("the router chose no session")
    return session, str(answer.get("action") or "")


def claim(mid):
    """Mark MID as being routed, atomically with the check that it is still
    pending, so a cancel cannot slip in between and be overridden by the
    delivery. serve() holds the worker lock, so only one worker runs and a
    claim it finds is a stale one from a worker that died mid-route, and is
    taken over."""
    def take():
        message = find(chat_fold(chat_read(0)[2]), mid)
        if message is None or message["state"] != "pending":
            return False
        _chat_append_locked({"t": "claim", "id": mid})
        return True
    return chat_locked(take)


def serve_once(state):
    """Route the oldest pending message, if any. Returns seconds to sleep."""
    fingerprint = chat_fingerprint()
    now = time.monotonic()
    if fingerprint == state.get("fingerprint") and now < state.get("retry_at", 0):
        return IDLE_TICK
    messages = chat_fold(chat_read(0)[2])
    # Only once the read succeeded: a failed read retries the same log.
    state["fingerprint"] = fingerprint
    pending = next((m for m in messages if m["state"] == "pending"), None)
    if pending is None:
        state["retry_at"] = float("inf")
        return IDLE_TICK
    if pending["id"] == state.get("failed") and now < state.get("retry_at", 0):
        return IDLE_TICK
    # A message is waiting: the idle deadline of an empty pass no longer
    # applies, so a claim that fails below is tried again on the next pass
    # instead of being skipped for as long as the log stays unchanged.
    state["retry_at"] = 0
    try:
        claimed = claim(pending["id"])
    except BaseException:
        state.pop("fingerprint", None)
        raise
    if not claimed:
        return 0
    try:
        pending = transcribe_message(pending)
        session, action = run_route(route_request(messages, pending))
    except (ChatError, OSError, subprocess.SubprocessError) as error:
        detail = str(error) or error.__class__.__name__
        print("agent-box-chat: route %s failed: %s" % (pending["id"], detail), file=sys.stderr, flush=True)
        chat_append({"t": "wait", "id": pending["id"], "error": detail})   # releases the claim
        if state.get("failed") == pending["id"]:
            state["backoff"] = min(state.get("backoff", RETRY_AFTER) * 2, RETRY_MAX)
        else:
            state["failed"], state["backoff"] = pending["id"], RETRY_AFTER
        state["retry_at"] = time.monotonic() + state["backoff"]
        state["fingerprint"] = chat_fingerprint()
        return IDLE_TICK
    chat_append({"t": "routed", "id": pending["id"], "session": session, "action": action})
    state.pop("failed", None)
    state["retry_at"] = 0
    return 0


def worker_lock():
    """Hold the per-workspace worker lock for the life of this process. The
    supervisor starts one worker, but `agent-box-chat serve` can also be run by
    hand, and two workers would both claim the same message: one failure would
    release the other's claim and a cancel could then land on a message that is
    being routed. A second worker waits here until the first exits; then an
    abandoned claim really is stale. The lock is released when the process
    dies, whatever the way."""
    chat_ensure_dir()
    fd = _chat_open(os.path.join(CHAT_DIR, "worker.lock"), os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("agent-box-chat: another worker is running; waiting for it to exit", file=sys.stderr, flush=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


SWEEP_EVERY = 3600


def serve():
    lock = worker_lock()   # noqa: F841 - kept open on purpose
    state = {}
    next_sweep = 0
    while True:
        try:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_EVERY
                chat_sweep_media()
            delay = serve_once(state)
        except (ChatError, OSError) as error:
            print("agent-box-chat: %s" % error, file=sys.stderr, flush=True)
            delay = RETRY_AFTER
        if delay:
            time.sleep(delay)


def owner_message(mid):
    if not chat_valid_id(mid) or not mid.startswith("w"):
        raise ChatError("not a chat message id: %r" % (mid,))
    message = find(chat_fold(chat_read(0)[2]), mid)
    if message is None:
        raise ChatError("no chat message %s" % mid)
    return message


def store_file(path):
    """Copy one file of the agent's into the chat's media folder. Opened once
    and checked as a regular file, so a path swapped for a symlink or a fifo
    between check and read cannot redirect or hang the copy."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError as error:
        raise ChatError("cannot read %s: %s" % (path, error.strerror or error))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ChatError("%s is not a regular file" % path)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as handle:
        return chat_media_store(handle, os.path.basename(path), info.st_size)


def reply(mid, words, paths=()):
    owner_message(mid)
    text = " ".join(words) if words and words != ["-"] else (
        "" if paths and not words else sys.stdin.read(CHAT_REPLY_MAX + 1))
    text = text.strip()
    if not text and not paths:
        raise ChatError("nothing to reply: give the text as arguments or on stdin")
    if len(paths) > CHAT_MEDIA_COUNT:
        raise ChatError("at most %d files per answer" % CHAT_MEDIA_COUNT)
    # `--file answer.txt` with no words is nearly always a long answer written
    # to a file first: the owner gets an empty bubble and a download.
    if not text and all(path.lower().endswith((".txt", ".md")) for path in paths):
        raise ChatError("--file attaches a file, it does not send its content. To send the "
                        "content as your answer: reply %s - < FILE. To attach it anyway, add "
                        "a line of text." % mid)
    chat_check_text(text)
    if len(text) > CHAT_REPLY_MAX:
        raise ChatError("reply longer than %d characters" % CHAT_REPLY_MAX)
    record = {"t": "out", "id": chat_new_id("o"), "re": mid, "text": text}
    stored = [store_file(path) for path in paths]

    def append():
        # The copies were made outside the lock; a file swept meanwhile (a pause
        # of more than the grace period) must not be named by an answer.
        if stored:
            record["files"] = chat_media_files([{"id": f["id"], "name": f["name"]} for f in stored])
        _chat_append_locked(record)
    chat_locked(append)
    print("replied to %s" % mid)


def ack(mid):
    message = owner_message(mid)
    if not message["acked"]:
        chat_append({"t": "ack", "id": mid})
    print("acknowledged %s" % mid)


def status():
    epoch, size, records = chat_read(0)
    messages = chat_fold(records)
    counts = {}
    for message in messages:
        counts[message["state"]] = counts.get(message["state"], 0) + 1
    print(json.dumps({"epoch": epoch, "bytes": size, "messages": len(messages), "states": counts}))


USAGE = "usage: agent-box-chat reply ID [--file PATH]... [TEXT...|-] | ack ID | serve | status"


def split_files(args):
    """(words, paths) from the arguments after a reply's id: each --file PATH
    (repeatable) is an attachment; everything else is the text. A lone "--"
    ends the options, so text that starts with "--file" can still be sent."""
    words, paths = [], []
    args = list(args)
    while args:
        word = args.pop(0)
        if word == "--":
            words.extend(args)
            break
        if word == "--file":
            if not args:
                raise ChatError("--file needs a path")
            paths.append(args.pop(0))
        elif word.startswith("--file="):
            paths.append(word[len("--file="):])
        else:
            words.append(word)
    return words, paths


HELP_FLAGS = ("-h", "--help")


def main(argv):
    # `reply ID --help` must not send "--help" as the message: a lone help
    # flag where the text would start prints usage instead. A longer text that
    # merely starts with a flag is still a message.
    if argv[:1] in (["-h"], ["--help"]) or (
            len(argv) == 3 and argv[0] == "reply" and argv[2] in HELP_FLAGS):
        print(USAGE)
        return 0
    if len(argv) >= 2 and argv[0] == "reply":
        words, paths = split_files(argv[2:])
        reply(argv[1], words, paths)
    elif len(argv) == 2 and argv[0] == "ack":
        ack(argv[1])
    elif argv == ["serve"]:
        serve()
    elif argv == ["status"]:
        status()
    else:
        print(USAGE, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ChatError as error:
        print("agent-box-chat: %s" % error, file=sys.stderr)
        sys.exit(1)
