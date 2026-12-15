# Web chat store (the PWA entry point): one append-only JSON-lines log per
# user, shared by the settings daemon (accepts messages, serves history) and
# agent-box-chat (routes them, records replies). Spliced above both files, so
# every global here carries a CHAT_ / chat_ prefix to stay clear of theirs.
#
# The log IS the durable inbox: a message is accepted when its "in" record is
# on disk, before any routing happens, so a daemon, worker or session that is
# down loses nothing. Records, one per line, each with "t" and "at":
#
#   head    {"epoch", "cids"}               first line; a new epoch = new file
#   in      {"id", "text", "re", "cid", "rp", "files"}  an owner message (re: the message it quotes;
#                                           rp: the owner message a quoted ANSWER belongs to,
#                                           resolved when the message is accepted; files: the
#                                           attachments, see below)
#   claim   {"id"}                          the worker is routing it; cannot be cancelled
#   wait    {"id", "error"}                 routing failed (releases the claim); retried
#   routed  {"id", "session", "action"}     the router delivered it
#   cancel  {"id"}                          the owner withdrew a pending message
#   ack     {"id"}                          the session started on it
#   transcript {"id", "text"}               what a voice message in it says, made on this box by the
#                                           worker before routing (empty: no speech found)
#   out     {"id", "re", "text", "files"}   the session's answer to message re
#
# Attachments live OUTSIDE the log, one file per attachment under media/, named
# by a generated id plus an extension taken from the sniffed type (never from
# the client). A record holds only {"id", "name", "type", "size"} per file:
# the name is kept for display, the type is what the box found in the first
# bytes. Compaction removes a media file once no kept record names it.
#
# A record's position is its byte offset, which only grows, so a client asks
# for "everything after N" with a seek. Compaction (past CHAT_MAX_BYTES) keeps
# the newest messages plus every message still waiting to route, and starts a
# new epoch; a client holding the old epoch reloads in full. The head of a
# compacted log carries the client ids of the messages it dropped
# (CHAT_KEEP_RECEIPTS of them), so a retry of an old send is still answered
# with its original id instead of being queued twice.
#
# A record is written whole or not at all: a short write is rolled back, and
# a torn last line left by a writer that died is cut off before the next
# append, so it can never swallow the record written after it. A reader takes
# the writer lock too (shared), so it never sees an append that is about to be
# rolled back, and the log and its directory entry are synced before a send is
# acknowledged.
import contextlib as chat_contextlib
import fcntl as chat_fcntl
import json as chat_json
import os as chat_os
import re as chat_re
import secrets as chat_secrets
import stat as chat_stat
import sys as chat_sys
import threading as chat_threading
import time as chat_time

CHAT_DIR = chat_os.path.join(chat_os.path.expanduser("~"), ".local/state/agent-box/chat")
CHAT_MAX_BYTES = 4 * 1024 * 1024
CHAT_KEEP_MESSAGES = 500
CHAT_KEEP_RECEIPTS = 2000     # client ids remembered across compactions
CHAT_MAX_PENDING = 200        # messages waiting to route before a send is refused
CHAT_TEXT_MAX = 16000         # one owner message, in characters
CHAT_REPLY_MAX = 64000        # one answer
CHAT_ID_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"
CHAT_MEDIA_MAX = 10 * 1024 * 1024   # one attachment, in bytes
CHAT_MEDIA_COUNT = 5                # attachments on one message or answer
CHAT_MEDIA_GRACE = 24 * 3600        # an unreferenced upload is kept this long (a send may still follow)
CHAT_NAME_MAX = 120
CHAT_TYPES = ("head", "in", "claim", "wait", "routed", "cancel", "ack", "transcript", "out")


class ChatError(Exception):
    pass


class ChatFull(ChatError):
    """Too many messages are already waiting to route."""


class ChatBadQuote(ChatError):
    """The message a send quotes is gone, so the router could not be told
    which session it continues."""


def chat_paths():
    return (chat_os.path.join(CHAT_DIR, "log.jsonl"),
            chat_os.path.join(CHAT_DIR, "lock"))


def chat_new_id(prefix):
    return prefix + "".join(chat_secrets.choice(CHAT_ID_CHARS) for _ in range(20))


CHAT_RASTER = ("image/png", "image/jpeg", "image/gif", "image/webp")
CHAT_RASTER_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
# Voice messages: the containers a browser's MediaRecorder (webm/opus, ogg, mp4/aac)
# and a phone's voice memo (mp3, wav) produce. The type is only a hint for the
# player and the transcriber; audio is still served as a download.
CHAT_AUDIO = ("audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav")
CHAT_AUDIO_EXT = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/mpeg": "mp3",
                  "audio/wav": "wav"}
CHAT_MEDIA_RE = chat_re.compile(r"f[a-z0-9]{20}\.[a-z0-9]{1,8}")


def chat_media_dir():
    return chat_os.path.join(CHAT_DIR, "media")


def chat_media_dir_checked():
    """The media directory, refused when it is a symlink (as the chat directory
    is), so stored media can never resolve outside the store."""
    directory = chat_media_dir()
    try:
        if chat_stat.S_ISLNK(chat_os.lstat(directory).st_mode):
            raise ChatError("the chat media directory is a symlink")
    except FileNotFoundError:
        pass
    return directory


def chat_valid_media(value):
    return isinstance(value, str) and CHAT_MEDIA_RE.fullmatch(value) is not None


def chat_sniff(head):
    """The type of a file from its first bytes: a common raster image or audio
    type, or the generic binary type. The client's idea of the type is never used."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[4:8] == b"ftyp":
        return "audio/mp4"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    return "application/octet-stream"


def chat_clean_name(name):
    """A client's file name, for display only: no path, no control characters
    or brackets (it is quoted into a prompt), a bounded length."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c if c.isprintable() and c not in "[]\x7f" else "_" for c in name).strip()
    return name[:CHAT_NAME_MAX] or "file"


def chat_extension(name):
    ext = chat_os.path.splitext(name)[1][1:].lower()
    return ext if chat_re.fullmatch(r"[a-z0-9]{1,8}", ext) else "bin"


def chat_media_store(source, name, size_hint=None):
    """Store the bytes read from SOURCE (a binary file object) as a new media
    file and return its record: {"id", "name", "type", "size"}. Refuses more
    than CHAT_MEDIA_MAX bytes while reading, never after. The extension of a
    raster image comes from its sniffed type; anything else keeps a safe
    extension of the name and is only ever served as a download."""
    if size_hint is not None and size_hint > CHAT_MEDIA_MAX:
        raise ChatError("file larger than %d MB" % (CHAT_MEDIA_MAX // (1024 * 1024)))
    directory = chat_media_dir_checked()
    chat_os.makedirs(directory, mode=0o700, exist_ok=True)
    chat_ensure_dir()
    chat_os.chmod(directory, 0o700)
    ident = chat_new_id("f")
    partial = chat_os.path.join(directory, ident + ".part")
    fd = _chat_open(partial, chat_os.O_WRONLY | chat_os.O_CREAT | chat_os.O_EXCL)
    total, head = 0, b""
    try:
        while True:
            block = source.read(1 << 16)
            if not block:
                break
            total += len(block)
            if total > CHAT_MEDIA_MAX:
                raise ChatError("file larger than %d MB" % (CHAT_MEDIA_MAX // (1024 * 1024)))
            if len(head) < 16:
                head += block[:16 - len(head)]
            _chat_write_all(fd, block)
        if total == 0:
            raise ChatError("the file is empty")
        chat_os.fsync(fd)
    except BaseException:
        chat_os.close(fd)
        chat_os.unlink(partial)
        raise
    chat_os.close(fd)
    kind = chat_sniff(head)
    clean = chat_clean_name(name)
    final = "%s.%s" % (ident, CHAT_RASTER_EXT.get(kind) or CHAT_AUDIO_EXT.get(kind) or chat_extension(clean))
    chat_os.rename(partial, chat_os.path.join(directory, final))
    _chat_fsync_dir(directory)
    return {"id": final, "name": clean, "type": kind, "size": total}


def chat_media_describe(entry):
    """The record for an attachment a client names ({"id", "name"}), rebuilt
    from the file on disk so nothing but the display name comes from the
    client; None when there is no such file."""
    ident = entry.get("id") if isinstance(entry, dict) else None
    if not chat_valid_media(ident):
        return None
    try:
        fd = chat_os.open(chat_os.path.join(chat_media_dir_checked(), ident),
                          chat_os.O_RDONLY | chat_os.O_NOFOLLOW | chat_os.O_NONBLOCK
                          | getattr(chat_os, "O_CLOEXEC", 0))
    except (OSError, ChatError):
        return None
    try:
        info = chat_os.fstat(fd)
        if not chat_stat.S_ISREG(info.st_mode):
            return None
        head = chat_os.read(fd, 16)
    finally:
        chat_os.close(fd)
    return {"id": ident, "name": chat_clean_name(entry.get("name")),
            "type": chat_sniff(head), "size": info.st_size}


def chat_media_files(entries):
    """Validate the attachments of one message: a list of at most
    CHAT_MEDIA_COUNT {"id", "name"} the box holds. Raises ChatError."""
    if not entries:
        return []
    if not isinstance(entries, list) or len(entries) > CHAT_MEDIA_COUNT:
        raise ChatError("at most %d files per message" % CHAT_MEDIA_COUNT)
    files, seen = [], set()
    for entry in entries:
        described = chat_media_describe(entry)
        if described is None:
            raise ChatError("an attached file is no longer on the box: attach it again")
        if described["id"] not in seen:
            seen.add(described["id"])
            files.append(described)
    return files


def chat_media_open(ident):
    """(fd, record) for a stored attachment, or None. The record's name is the
    one the log holds for it (display only); the type is sniffed again."""
    described = chat_media_describe({"id": ident})
    if described is None:
        return None
    for _, record in reversed(chat_read(0)[2]):
        for entry in record.get("files") or []:
            if isinstance(entry, dict) and entry.get("id") == ident:
                described["name"] = chat_clean_name(entry.get("name"))
                break
        else:
            continue
        break
    try:
        fd = chat_os.open(chat_os.path.join(chat_media_dir_checked(), ident),
                          chat_os.O_RDONLY | chat_os.O_NOFOLLOW | chat_os.O_NONBLOCK
                          | getattr(chat_os, "O_CLOEXEC", 0))
    except (OSError, ChatError):
        return None
    return fd, described


def chat_media_sweep(keep):
    """Remove media files no kept record names, once past the grace period (a
    freshly uploaded file has no record until its message is sent). Called
    with the writer lock held."""
    try:
        directory = chat_media_dir_checked()
        names = chat_os.listdir(directory)
    except (OSError, ChatError):
        return
    now = chat_time.time()
    for name in names:
        if name in keep:
            continue
        path = chat_os.path.join(directory, name)
        try:
            if now - chat_os.lstat(path).st_mtime > CHAT_MEDIA_GRACE:
                chat_os.unlink(path)
        except OSError:
            pass


def chat_sweep_media():
    """Expire abandoned uploads on their own clock: compaction only runs when
    the log grows, and an upload that is never sent adds no record. Keeps every
    file a record of the log still names. Takes the writer lock."""
    def run():
        keep = {entry.get("id") for _, record in chat_read(0)[2]
                for entry in record.get("files") or [] if isinstance(entry, dict)}
        chat_media_sweep(keep)
    chat_locked(run)


def chat_valid_id(value):
    return (isinstance(value, str) and 2 <= len(value) <= 64
            and all(c in CHAT_ID_CHARS for c in value[1:]) and value[0] in "wo")


def _chat_fsync_dir(path):
    """Sync a directory, so an entry created or replaced in it survives a
    crash. Only this directory, never the whole filesystem."""
    fd = chat_os.open(path, chat_os.O_RDONLY | getattr(chat_os, "O_DIRECTORY", 0)
                      | getattr(chat_os, "O_CLOEXEC", 0))
    try:
        chat_os.fsync(fd)
    finally:
        chat_os.close(fd)


def _chat_sync_tree():
    """Sync the log's directory and each directory above it up to the home,
    so the log's entry, and the entry of every directory made for it, survive
    a crash. Run on EVERY append, under the writer lock, rather than only when
    a directory was just created: whether the directory exists says nothing
    about whether an earlier writer finished (or got to) syncing it, and a
    failed sync must fail the send again on retry, not be skipped."""
    home = chat_os.path.expanduser("~")
    directory = chat_os.path.dirname(chat_paths()[0])
    for _ in range(6):
        _chat_fsync_dir(directory)
        parent = chat_os.path.dirname(directory)
        if directory == home or parent == directory:
            break
        directory = parent


def chat_ensure_dir():
    chat_os.makedirs(CHAT_DIR, mode=0o700, exist_ok=True)
    if chat_os.path.islink(CHAT_DIR):
        raise ChatError("chat directory cannot be a symlink")
    chat_os.chmod(CHAT_DIR, 0o700)


def _chat_open(path, flags):
    # O_NOFOLLOW: a symlink planted at the log or lock must not redirect writes.
    fd = chat_os.open(path, flags | chat_os.O_NOFOLLOW | getattr(chat_os, "O_CLOEXEC", 0), 0o600)
    return fd


def chat_check_text(text):
    """Text the log and the router can carry: no NUL (it ends up in argv when
    the router starts a session) and valid Unicode (no lone surrogate)."""
    if "\x00" in text:
        raise ChatError("message contains a NUL character")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ChatError("message is not valid Unicode text")


def _chat_line(record):
    return (chat_json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _chat_write_all(fd, data):
    view = memoryview(data)
    while view:
        written = chat_os.write(fd, view)
        if written <= 0:
            raise OSError("short write to the chat log")
        view = view[written:]


def _chat_write_head(fd, cids=(), kept=0):
    head = {"t": "head", "at": int(chat_time.time()), "epoch": chat_new_id("w")[1:13]}
    if cids:
        head["cids"] = list(cids)
    if kept:
        head["kept"] = kept
    _chat_write_all(fd, _chat_line(head))


def _chat_repair_tail(fd, size):
    """Cut a torn last line (a writer that died mid-record) so the next record
    starts on a line of its own. Returns the new size. A record can be far
    longer than any one read, so this walks back in chunks to the last newline
    and only treats the start of the FILE as the start of the line."""
    if size == 0:
        return 0
    end = size
    while end > 0:
        start = max(0, end - (1 << 16))
        chat_os.lseek(fd, start, chat_os.SEEK_SET)
        block = chat_os.read(fd, end - start)
        if end == size and block.endswith(b"\n"):
            return size
        cut = block.rfind(b"\n")
        if cut >= 0:
            keep = start + cut + 1
            chat_os.ftruncate(fd, keep)
            return keep
        end = start
    chat_os.ftruncate(fd, 0)
    return 0


_chat_held = chat_threading.local()   # per thread: the writer lock is held, do not take it again


def chat_locked(action):
    """Run action() with the log's writer lock held (it may call
    _chat_append_locked), so a read-check-append is atomic against every
    other writer: the daemon, the worker and the reply command."""
    chat_ensure_dir()
    lock_fd = _chat_open(chat_paths()[1], chat_os.O_RDWR | chat_os.O_CREAT)
    try:
        chat_fcntl.flock(lock_fd, chat_fcntl.LOCK_EX)
        _chat_held.depth = getattr(_chat_held, "depth", 0) + 1
        try:
            return action()
        finally:
            _chat_held.depth -= 1
    finally:
        chat_os.close(lock_fd)


def _chat_shared_lock():
    """A shared hold on the writer lock for one read; the fd to close, None
    when this thread already holds the lock, or False when there is no lock
    file: a writer creates the lock before the log, so no lock means no log
    and the read is the empty first-use snapshot (opening the log anyway could
    return a line the first writer is about to roll back)."""
    if getattr(_chat_held, "depth", 0):
        return None
    try:
        lock_fd = _chat_open(chat_paths()[1], chat_os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        chat_fcntl.flock(lock_fd, chat_fcntl.LOCK_SH)
    except BaseException:
        chat_os.close(lock_fd)
        raise
    return lock_fd


def chat_append(record):
    """Append one record and return its offset. Creates the log (with its head
    line) on first use, and compacts it when it has grown past CHAT_MAX_BYTES."""
    return chat_locked(lambda: _chat_append_locked(record))


def _chat_head():
    """The log's first line as a dict ({} when there is none yet)."""
    try:
        fd = _chat_open(chat_paths()[0], chat_os.O_RDONLY)
    except FileNotFoundError:
        return {}
    with chat_os.fdopen(fd, "rb") as handle:
        try:
            head = chat_json.loads(handle.readline())
        except ValueError:
            return {}
    return head if isinstance(head, dict) else {}


def _chat_append_locked(record):
    if record.get("t") not in CHAT_TYPES or record.get("t") == "head":
        raise ChatError("bad record type")
    line = _chat_line(dict(record, at=int(chat_time.time())))
    log = chat_paths()[0]
    fd = _chat_open(log, chat_os.O_RDWR | chat_os.O_CREAT | chat_os.O_APPEND)
    try:
        size = _chat_repair_tail(fd, chat_os.fstat(fd).st_size)
        if size == 0:
            _chat_write_head(fd)
        offset = chat_os.fstat(fd).st_size
        try:
            _chat_write_all(fd, line)
            chat_os.fsync(fd)
        except OSError:
            # Never leave half a record behind: the next append would join it.
            chat_os.ftruncate(fd, offset)
            raise
        size = offset + len(line)
    finally:
        chat_os.close(fd)
    # The log's entry in its directory (and the directories above it), before
    # the send is acknowledged. A failure raises: the record is on disk and
    # visible, so a retry with the same client id is answered by chat_accept,
    # which syncs again before it returns.
    _chat_sync_tree()
    # Compact past the size limit, but only once the log has grown by a real
    # amount since the last rewrite: history that is retained on purpose (a
    # pending message is never dropped) can sit above the limit, and rewriting
    # it on every append would fsync megabytes under the writer lock each time.
    if size > max(CHAT_MAX_BYTES, int(_chat_head().get("kept") or 0) + CHAT_MAX_BYTES // 2):
        try:
            _chat_compact(log)
        except OSError as error:
            # The record above is synced and the old log is still the
            # authoritative copy: this append succeeded. A failed rewrite (no
            # space for the temporary copy) is retried on the next append;
            # failing the append would make a retry add the record twice.
            print("agent-box-chat: compaction failed: %s" % error, file=chat_sys.stderr, flush=True)
        # After compaction the record lives at a new offset in a new
        # epoch; the caller only needs to know it is on disk.
    return offset


def chat_receipts():
    """Client ids of messages a compaction dropped (from the head line)."""
    log = chat_paths()[0]
    try:
        fd = _chat_open(log, chat_os.O_RDONLY)
    except FileNotFoundError:
        return []
    with chat_os.fdopen(fd, "rb") as handle:
        try:
            cids = chat_json.loads(handle.readline()).get("cids") or []
        except (ValueError, AttributeError):
            return []
    return [c for c in cids if isinstance(c, str)]


def _chat_compact(log):
    """Keep the newest CHAT_KEEP_MESSAGES messages, and every message still
    waiting to route however old, with their records, under a new epoch.
    Called with the lock held."""
    records = chat_read(0)[2]
    messages = chat_fold(records)
    keep = {m["id"] for m in messages[-CHAT_KEEP_MESSAGES:]}
    keep.update(m["id"] for m in messages if m["state"] == "pending")
    dropped = [r.get("cid") for _, r in records
               if r.get("t") == "in" and r.get("id") not in keep and r.get("cid")]
    cids = (chat_receipts() + dropped)[-CHAT_KEEP_RECEIPTS:]
    lines = []
    for _, record in records:
        owner = record.get("re") if record.get("t") == "out" else record.get("id")
        if record.get("t") != "head" and owner in keep:
            lines.append(_chat_line(record))
    pending = log + ".%d.tmp" % chat_os.getpid()
    fd = _chat_open(pending, chat_os.O_WRONLY | chat_os.O_CREAT | chat_os.O_TRUNC)
    try:
        # "kept": the bytes retained on purpose, which the next compaction
        # measures its growth from.
        _chat_write_head(fd, cids, kept=sum(len(line) for line in lines))
        for line in lines:
            _chat_write_all(fd, line)
        chat_os.fsync(fd)
    except BaseException:
        chat_os.close(fd)
        chat_os.unlink(pending)
        raise
    chat_os.close(fd)
    chat_os.replace(pending, log)
    _chat_fsync_dir(chat_os.path.dirname(log))
    # The dropped messages' attachments go with them, at once; anything else
    # nobody names (an upload never sent) goes once it is past the grace period.

    def named(items):
        return {entry.get("id") for _, record in items
                for entry in record.get("files") or [] if isinstance(entry, dict)}
    kept_files = named((o, r) for o, r in records
                       if (r.get("re") if r.get("t") == "out" else r.get("id")) in keep)
    for ident in named(records) - kept_files:
        if chat_valid_media(ident):
            with chat_contextlib.suppress(OSError):
                chat_os.unlink(chat_os.path.join(chat_media_dir(), ident))
    chat_media_sweep(kept_files)


def chat_read(after=0):
    """(epoch, next_offset, [(offset, record)...]) for records after the
    given offset. A missing log reads as empty with epoch "". A torn or
    unparsable line is skipped, never fatal."""
    log = chat_paths()[0]
    lock_fd = _chat_shared_lock()
    if lock_fd is False:
        return "", 0, []
    try:
        return _chat_read_unlocked(log, after)
    finally:
        if lock_fd is not None:
            chat_os.close(lock_fd)


def _chat_read_unlocked(log, after):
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
                             "at": record.get("at"), "cid": record.get("cid"), "rp": record.get("rp"),
                             "state": "pending", "files": record.get("files") or [],
                             "session": None, "error": None, "acked": False, "cancelled": False,
                             "claimed": False}
            order.append(mid)
        elif kind == "out":
            parent = messages.get(record.get("re"))
            if parent is not None:
                parent.setdefault("answers", []).append(
                    {"id": mid, "text": record.get("text") or "", "at": record.get("at"),
                     "files": record.get("files") or []})
        elif mid in messages:
            message = messages[mid]
            if kind == "claim" and message["state"] == "pending":
                message["claimed"] = True
            elif kind == "wait" and message["state"] == "pending":
                message.update(error=record.get("error"), claimed=False)
            elif kind == "routed":
                message.update(state="routed", session=record.get("session"),
                               action=record.get("action"), error=None, claimed=False)
            elif kind == "cancel" and message["state"] == "pending" and not message["claimed"]:
                message.update(state="cancelled", cancelled=True)
            elif kind == "ack":
                message["acked"] = True
            elif kind == "transcript":
                message["transcript"] = record.get("text") or ""
    return [messages[mid] for mid in order]
