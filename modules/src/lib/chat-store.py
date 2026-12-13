# Web chat store (the PWA entry point): one append-only JSON-lines log per
# user, shared by the settings daemon (accepts messages, serves history) and
# agent-box-chat (routes them, records replies). Spliced above both files, so
# every global here carries a CHAT_ / chat_ prefix to stay clear of theirs.
#
# The log IS the durable inbox: a message is accepted when its "in" record is
# on disk, before any routing happens, so a daemon, worker or session that is
# down loses nothing. Records, one per line, each with "t" and "at":
#
#   head    {"epoch"}                       first line; a new epoch = new file
#   in      {"id", "text", "re", "cid"}     an owner message (re: the message it quotes)
#   wait    {"id", "error"}                 routing failed; the worker retries
#   routed  {"id", "session", "action"}     the router delivered it
#   cancel  {"id"}                          the owner withdrew a pending message
#   ack     {"id"}                          the session started on it
#   out     {"id", "re", "text"}            the session's answer to message re
#
# A record's position is its byte offset, which only grows, so a client asks
# for "everything after N" with a seek. Compaction (past CHAT_MAX_BYTES) keeps
# the newest messages and starts a new epoch; a client holding the old epoch
# reloads in full.
import fcntl as chat_fcntl
import json as chat_json
import os as chat_os
import secrets as chat_secrets
import time as chat_time

CHAT_DIR = chat_os.path.join(chat_os.path.expanduser("~"), ".local/state/agent-box/chat")
CHAT_MAX_BYTES = 4 * 1024 * 1024
CHAT_KEEP_MESSAGES = 500
CHAT_TEXT_MAX = 16000         # one owner message, in characters
CHAT_REPLY_MAX = 64000        # one answer
CHAT_ID_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"
CHAT_TYPES = ("head", "in", "wait", "routed", "cancel", "ack", "out")


class ChatError(Exception):
    pass


def chat_paths():
    return (chat_os.path.join(CHAT_DIR, "log.jsonl"),
            chat_os.path.join(CHAT_DIR, "lock"))


def chat_new_id(prefix):
    return prefix + "".join(chat_secrets.choice(CHAT_ID_CHARS) for _ in range(20))


def chat_valid_id(value):
    return (isinstance(value, str) and 2 <= len(value) <= 64
            and all(c in CHAT_ID_CHARS for c in value[1:]) and value[0] in "wo")


def chat_ensure_dir():
    chat_os.makedirs(CHAT_DIR, mode=0o700, exist_ok=True)
    if chat_os.path.islink(CHAT_DIR):
        raise ChatError("chat directory cannot be a symlink")
    chat_os.chmod(CHAT_DIR, 0o700)


def _chat_open(path, flags):
    # O_NOFOLLOW: a symlink planted at the log or lock must not redirect writes.
    fd = chat_os.open(path, flags | chat_os.O_NOFOLLOW | getattr(chat_os, "O_CLOEXEC", 0), 0o600)
    return fd


def _chat_write_head(fd):
    line = chat_json.dumps({"t": "head", "at": int(chat_time.time()),
                            "epoch": chat_new_id("w")[1:13]}) + "\n"
    chat_os.write(fd, line.encode())


def chat_append(record):
    """Append one record and return its offset. Creates the log (with its head
    line) on first use, and compacts it when it has grown past CHAT_MAX_BYTES."""
    if record.get("t") not in CHAT_TYPES or record.get("t") == "head":
        raise ChatError("bad record type")
    record = dict(record, at=int(chat_time.time()))
    line = (chat_json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    chat_ensure_dir()
    log, lock = chat_paths()
    lock_fd = _chat_open(lock, chat_os.O_RDWR | chat_os.O_CREAT)
    try:
        chat_fcntl.flock(lock_fd, chat_fcntl.LOCK_EX)
        fd = _chat_open(log, chat_os.O_RDWR | chat_os.O_CREAT | chat_os.O_APPEND)
        try:
            if chat_os.fstat(fd).st_size == 0:
                _chat_write_head(fd)
            offset = chat_os.fstat(fd).st_size
            chat_os.write(fd, line)
            chat_os.fsync(fd)
            size = offset + len(line)
        finally:
            chat_os.close(fd)
        if size > CHAT_MAX_BYTES:
            _chat_compact(log)
            # After compaction the record lives at a new offset in a new
            # epoch; the caller only needs to know it is on disk.
        return offset
    finally:
        chat_os.close(lock_fd)


def _chat_compact(log):
    """Keep the newest CHAT_KEEP_MESSAGES messages and everything after the
    oldest of them, under a new epoch. Called with the lock held."""
    records = chat_read(0)[2]
    ins = [i for i, (_, r) in enumerate(records) if r.get("t") == "in"]
    start = ins[-CHAT_KEEP_MESSAGES] if len(ins) > CHAT_KEEP_MESSAGES else 0
    pending = log + ".%d.tmp" % chat_os.getpid()
    fd = _chat_open(pending, chat_os.O_WRONLY | chat_os.O_CREAT | chat_os.O_TRUNC)
    try:
        _chat_write_head(fd)
        for _, record in records[start:]:
            if record.get("t") != "head":
                chat_os.write(fd, (chat_json.dumps(record, ensure_ascii=False,
                                                   separators=(",", ":")) + "\n").encode())
        chat_os.fsync(fd)
    finally:
        chat_os.close(fd)
    chat_os.replace(pending, log)


def chat_read(after=0):
    """(epoch, next_offset, [(offset, record)...]) for records after the
    given offset. A missing log reads as empty with epoch "". A torn or
    unparsable line is skipped, never fatal."""
    log = chat_paths()[0]
    try:
        fd = _chat_open(log, chat_os.O_RDONLY)
    except FileNotFoundError:
        return "", 0, []
    with chat_os.fdopen(fd, "rb") as handle:
        head = handle.readline()
        try:
            epoch = str(chat_json.loads(head).get("epoch") or "")
        except (ValueError, AttributeError):
            epoch = ""
        records = []
        position = max(int(after or 0), len(head))
        handle.seek(position)
        for raw in handle:
            offset, position = position, position + len(raw)
            if not raw.endswith(b"\n"):
                position = offset   # a write in flight: read it next time
                break
            try:
                record = chat_json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("t") in CHAT_TYPES:
                records.append((offset, record))
        return epoch, position, records


def chat_fingerprint():
    """Changes whenever the log does (a new record or a compaction)."""
    try:
        st = chat_os.stat(chat_paths()[0])
    except OSError:
        return "none"
    return "%d:%d:%d" % (st.st_ino, st.st_size, st.st_mtime_ns)


def chat_fold(records):
    """Messages in log order, each a dict with its state: the newest view of
    every inbound message and the answers that quote it."""
    messages = {}
    order = []
    for _, record in records:
        kind, mid = record.get("t"), record.get("id")
        if kind == "in" and mid not in messages:
            messages[mid] = {"id": mid, "text": record.get("text") or "", "re": record.get("re"),
                             "at": record.get("at"), "state": "pending", "session": None,
                             "error": None, "acked": False, "cancelled": False}
            order.append(mid)
        elif kind == "out":
            parent = messages.get(record.get("re"))
            if parent is not None:
                parent.setdefault("answers", []).append(
                    {"id": mid, "text": record.get("text") or "", "at": record.get("at")})
        elif mid in messages:
            message = messages[mid]
            if kind == "wait" and message["state"] == "pending":
                message["error"] = record.get("error")
            elif kind == "routed":
                message.update(state="routed", session=record.get("session"),
                               action=record.get("action"), error=None)
            elif kind == "cancel" and message["state"] == "pending":
                message.update(state="cancelled", cancelled=True)
            elif kind == "ack":
                message["acked"] = True
    return [messages[mid] for mid in order]
