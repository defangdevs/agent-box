"""Durable source-neutral turn queue for routed sessions."""

import fcntl
import re
import sqlite3


def checked_route_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("expected a 32-digit hexadecimal route ID")
    return value


def checked_source(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}", value):
        raise ValueError("invalid routed source")
    return value


class RoutedQueue:
    DATABASE = ".local/state/agent-box/routed-worker/queue.sqlite3"

    @classmethod
    def exists(cls, home):
        return (home / cls.DATABASE).is_file()

    def __init__(self, home):
        path = home / self.DATABASE
        self.root = path.parent
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        # Discarded or delivered payloads should not remain in free pages.
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                route_id TEXT PRIMARY KEY,
                native_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                route_id TEXT NOT NULL,
                source TEXT NOT NULL,
                message_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                prompt TEXT,
                reply TEXT,
                error TEXT,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                UNIQUE (route_id, source, message_id)
            );
            CREATE INDEX IF NOT EXISTS turns_route ON turns (route_id, status, seq);
            CREATE INDEX IF NOT EXISTS turns_source ON turns (source, status, seq);
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def submit(self, route, source, message_id, prompt):
        checked_route_id(route)
        checked_source(source)
        if not isinstance(message_id, str) or not 1 <= len(message_id) <= 512:
            raise ValueError("invalid routed message ID")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 400_000:
            raise ValueError("invalid routed prompt")
        with self.db:
            self.db.execute("""
                INSERT INTO turns (route_id, source, message_id, prompt) VALUES (?, ?, ?, ?)
                ON CONFLICT (route_id, source, message_id) DO NOTHING
            """, (route, source, message_id, prompt))

    def cancel(self, route, source, message_id):
        """Drop a turn that never started, for a route whose session was not created."""
        with self.db:
            self.db.execute("DELETE FROM turns WHERE route_id = ? AND source = ? AND message_id = ? "
                            "AND status = 'queued'", (checked_route_id(route), checked_source(source), message_id))

    def lock(self, route):
        lock = (self.root / (checked_route_id(route) + ".lock")).open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except BaseException:
            lock.close()
            raise
        return lock

    def next_turn(self, route):
        # Called under the route lock. A worker killed mid-turn leaves it
        # running so the next activation retries it before later turns.
        with self.db:
            return self.db.execute("""
                UPDATE turns SET status = 'running' WHERE seq = (
                    SELECT seq FROM turns WHERE route_id = ? AND status IN ('queued', 'running')
                    ORDER BY seq LIMIT 1
                ) RETURNING seq, prompt
            """, (route,)).fetchone()

    def conversation(self, route):
        row = self.db.execute("SELECT native_id FROM conversations WHERE route_id = ?", (route,)).fetchone()
        return row["native_id"] if row else None

    def remember(self, route, native_id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO conversations VALUES (?, ?)", (route, native_id))

    def finish(self, route, seq, *, native_id=None, reply=None, error=None):
        # The result and native ID commit together. A delivery retry therefore
        # reads the result without repeating the turn.
        with self.db:
            if native_id:
                self.db.execute("INSERT OR IGNORE INTO conversations VALUES (?, ?)", (route, native_id))
            self.db.execute("""
                UPDATE turns SET status = 'ready', prompt = NULL, reply = ?, error = ?
                WHERE route_id = ? AND seq = ? AND status = 'running'
            """, (reply, error, route, seq))

    def poll(self, source, after=0):
        # A window of 50 after SEQ AFTER: a caller that keeps failed events
        # for a retry pages past them with the last seq it saw.
        return [dict(row) for row in self.db.execute("""
            SELECT seq, route_id, message_id, status, reply, error, acknowledged
            FROM turns WHERE source = ? AND seq > ? AND (status = 'ready' OR (status = 'running' AND acknowledged = 0))
            ORDER BY seq LIMIT 50
        """, (checked_source(source), int(after)))]

    def confirm(self, source, seq, *, delivered=False):
        with self.db:
            if delivered:
                self.db.execute("""
                    UPDATE turns SET status = 'done', reply = NULL, error = NULL
                    WHERE source = ? AND seq = ? AND status = 'ready'
                """, (checked_source(source), seq))
            else:
                self.db.execute("UPDATE turns SET acknowledged = 1 WHERE source = ? AND seq = ?",
                                (checked_source(source), seq))

    def discard(self, source):
        with self.db:
            self.db.execute("DELETE FROM turns WHERE source = ?", (checked_source(source),))
