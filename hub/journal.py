"""Crash-safe device requests. Agent turns with uncertain outcomes are never replayed."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class RequestConflict(ValueError):
    """A client reused an upload ID for different audio."""


class QueueFull(RuntimeError):
    pass


class Journal:
    def __init__(self, path: Path, capacity: int = 8, history_capacity: int = 10000, device_capacity: int = 32, reply_audio_capacity: int = 32 * 1024 * 1024):
        path = Path(path)
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create with private permissions before SQLite writes any household data.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        # DELETE mode + secure_delete avoids retaining recordings/transcripts in
        # historical WAL frames after logical deletion. Commit removes rollback journals.
        self._db.execute("PRAGMA journal_mode=DELETE")
        self._db.execute("PRAGMA secure_delete=ON")
        self.capacity = capacity
        self.history_capacity = history_capacity
        self.device_capacity = device_capacity
        self.reply_audio_capacity = reply_audio_capacity
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, session TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, device TEXT NOT NULL, client_id TEXT NOT NULL,
                digest TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                status TEXT NOT NULL, wav BLOB, transcript TEXT NOT NULL DEFAULT '',
                reply TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '', speech_status TEXT NOT NULL DEFAULT 'pending',
                audio BLOB, UNIQUE(device, client_id)
            );
            CREATE INDEX IF NOT EXISTS requests_queue ON requests(status, created);
            CREATE TABLE IF NOT EXISTS request_pages (
                request_id TEXT PRIMARY KEY,
                page TEXT NOT NULL CHECK(page IN ('weather','today','groceries'))
            );
        """)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(requests)")}
        if "confirmed_at" not in columns:
            with self._db:
                self._db.execute("ALTER TABLE requests ADD COLUMN confirmed_at REAL NOT NULL DEFAULT 0")
        row = self._db.execute("SELECT sql FROM sqlite_master WHERE name='request_pages'").fetchone()
        if row is not None and "'weather'" not in row["sql"]:
            with self._db:
                self._db.execute("ALTER TABLE request_pages RENAME TO request_pages_old")
                self._db.execute("""CREATE TABLE request_pages (
                        request_id TEXT PRIMARY KEY,
                        page TEXT NOT NULL CHECK(page IN ('weather','today','groceries'))
                    )""")
                self._db.execute("INSERT INTO request_pages SELECT * FROM request_pages_old")
                self._db.execute("DROP TABLE request_pages_old")

    def close(self):
        with self._lock:
            self._db.close()

    @staticmethod
    def _public(row):
        return {k: row[k] for k in row.keys() if k not in ("wav", "audio", "digest", "transcript")}

    def session(self, device: str) -> str:
        if not device or len(device) > 128:
            raise ValueError("invalid device identifier")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            existing = self._db.execute("SELECT session FROM devices WHERE id=?", (device,)).fetchone()
            if existing:
                return existing[0]
            if self._db.execute("SELECT COUNT(*) FROM devices").fetchone()[0] >= self.device_capacity:
                raise QueueFull("device registration capacity reached")
            self._db.execute("INSERT INTO devices VALUES (?, ?)",
                             (device, "hearth_" + uuid.uuid4().hex))
            return self._db.execute("SELECT session FROM devices WHERE id=?", (device,)).fetchone()[0]

    def accept(self, device: str, client_id: str, wav: bytes, *, now=None):
        if not device or len(device) > 128 or not client_id or len(client_id) > 64:
            raise ValueError("device and upload ID are required")
        if not wav or len(wav) > 4 * 1024 * 1024:
            raise ValueError("audio must be between 1 byte and 4 MiB")
        now = time.time() if now is None else now
        digest = hashlib.sha256(wav).hexdigest()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT * FROM requests WHERE device=? AND client_id=?",
                                   (device, client_id)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise RequestConflict("upload ID already belongs to different audio")
                return self._public(row)
            if self.depth() >= self.capacity:
                raise QueueFull("terminal queue is full")
            if self._db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] >= self.history_capacity:
                # Fail closed instead of deleting dedupe IDs and replaying old uploads.
                raise QueueFull("request history capacity reached; retention review required")
            request_id = uuid.uuid4().hex
            self._db.execute("""INSERT INTO requests
                (id,device,client_id,digest,created,updated,status,wav)
                VALUES (?,?,?,?,?,?,'queued',?)""",
                (request_id, device, client_id, digest, now, now, wav))
            return self._public(self._db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone())

    def depth(self):
        with self._lock:
            return self._db.execute("""SELECT COUNT(*) FROM requests WHERE status IN
                ('queued','transcribing','processing','needs_confirmation')""").fetchone()[0]

    def get(self, device: str, request_id: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM requests WHERE device=? AND id=?",
                                   (device, request_id)).fetchone()
            return self._public(row) if row else None

    def by_upload(self, device: str, client_id: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM requests WHERE device=? AND client_id=?", (device, client_id)).fetchone()
            return self._public(row) if row else None

    def latest(self, device: str, *, completed=False):
        with self._lock:
            query = "SELECT * FROM requests WHERE device=?"
            if completed:
                query += " AND status='completed'"
            query += " ORDER BY created DESC,rowid DESC LIMIT 1"
            row = self._db.execute(query, (device,)).fetchone()
            return self._public(row) if row else None

    def clear_audio(self, device: str, request_id: str):
        with self._lock, self._db:
            cursor = self._db.execute("UPDATE requests SET audio=NULL,speech_status='delivered' WHERE device=? AND id=? AND status='completed' AND speech_status IN ('ready','delivered','expired')",
                                      (device, request_id))
            return bool(cursor.rowcount)

    def claim(self):
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT * FROM requests WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not row:
                return None
            self._db.execute("UPDATE requests SET status='transcribing',updated=? WHERE id=?",
                             (time.time(), row["id"]))
            return dict(row)

    def begin_agent(self, request_id: str, transcript: str):
        # Commit this boundary BEFORE making any network request to Hermes.
        with self._lock, self._db:
            cursor = self._db.execute("""UPDATE requests SET status='processing',transcript=?,
                wav=NULL,updated=? WHERE id=? AND status='transcribing'""",
                (transcript, time.time(), request_id))
            if cursor.rowcount != 1:
                raise ValueError("request is not transcribing")

    def set_page(self, request_id: str, page: str):
        if page not in ("weather", "today", "groceries"):
            raise ValueError("unknown device page")
        with self._lock, self._db:
            cursor = self._db.execute("""INSERT INTO request_pages(request_id,page)
                SELECT id,? FROM requests WHERE id=? AND device='note4c' AND status='processing'
                ON CONFLICT(request_id) DO UPDATE SET page=excluded.page""", (page, request_id))
            if cursor.rowcount != 1:
                raise ValueError("page selection requires an active Note4C request")

    def page(self, request_id: str):
        with self._lock:
            row = self._db.execute("""SELECT page FROM request_pages JOIN requests
                ON requests.id=request_pages.request_id
                WHERE requests.id=? AND device='note4c' AND status='completed'""", (request_id,)).fetchone()
            return row[0] if row else ""

    def unconfirmed_uncertain(self, device: str):
        """Uncertain requests whose Telegram confirmation has not gone out yet."""
        with self._lock:
            rows = self._db.execute("""SELECT id,transcript FROM requests
                WHERE device=? AND status='uncertain' AND confirmed_at=0 ORDER BY created,rowid""",
                (device,)).fetchall()
            return [(row["id"], row["transcript"]) for row in rows]

    def mark_confirmed(self, request_id: str):
        # Once the family has been told over Telegram, the uncertainty is
        # resolved as far as the device is concerned: the banner and the error
        # state must not outlive the confirmation forever.
        with self._lock, self._db:
            self._db.execute("UPDATE requests SET confirmed_at=?,status='notified' WHERE id=? AND status='uncertain'",
                             (time.time(), request_id))

    def transcript(self, request_id: str) -> str:
        """Server-side only: what was heard, retained solely for uncertain outcomes."""
        with self._lock:
            row = self._db.execute("SELECT transcript FROM requests WHERE id=?", (request_id,)).fetchone()
            return row[0] if row else ""

    def set_run(self, request_id: str, run_id: str):
        with self._lock, self._db:
            self._db.execute("UPDATE requests SET run_id=?,updated=? WHERE id=?",
                             (run_id, time.time(), request_id))

    def complete(self, request_id: str, reply: str):
        with self._lock, self._db:
            cursor = self._db.execute("""UPDATE requests SET status='completed',reply=?,
                transcript='',wav=NULL,updated=? WHERE id=? AND status IN ('processing','needs_confirmation')""",
                (reply, time.time(), request_id))
            if cursor.rowcount != 1:
                raise ValueError("request is not processing")

    def fail(self, request_id: str, error: str, *, uncertain=False):
        # An uncertain outcome keeps its transcript so the family can be told
        # what was heard; hard failures wipe it like completions do.
        with self._lock, self._db:
            if uncertain:
                self._db.execute("""UPDATE requests SET status='uncertain',error=?,wav=NULL,
                    speech_status='unavailable',updated=? WHERE id=? AND status!='completed'""",
                    (error, time.time(), request_id))
            else:
                self._db.execute("""UPDATE requests SET status='failed',error=?,wav=NULL,transcript='',
                    speech_status='unavailable',updated=? WHERE id=? AND status!='completed'""",
                    (error, time.time(), request_id))

    def speech_failed(self, request_id: str):
        with self._lock, self._db:
            self._db.execute("UPDATE requests SET speech_status='failed',updated=? WHERE id=? AND status='completed' AND speech_status='pending'",
                             (time.time(), request_id))

    def set_audio(self, request_id: str, audio: bytes):
        if not audio or len(audio) > min(4 * 1024 * 1024, self.reply_audio_capacity):
            raise ValueError("invalid reply audio size")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            eligible = self._db.execute("SELECT id FROM requests WHERE id=? AND status='completed' AND speech_status IN ('pending','failed')", (request_id,)).fetchone()
            if not eligible:
                return
            used = self._db.execute("SELECT COALESCE(SUM(LENGTH(audio)),0) FROM requests").fetchone()[0]
            for old in self._db.execute("SELECT id,LENGTH(audio) AS bytes FROM requests WHERE audio IS NOT NULL ORDER BY created,rowid").fetchall():
                if used + len(audio) <= self.reply_audio_capacity:
                    break
                self._db.execute("UPDATE requests SET audio=NULL,speech_status='expired' WHERE id=?", (old["id"],))
                used -= old["bytes"]
            self._db.execute("UPDATE requests SET audio=?,speech_status='ready',updated=? WHERE id=? AND status='completed' AND speech_status IN ('pending','failed')",
                             (audio, time.time(), request_id))

    def audio(self, device: str, request_id: str):
        with self._lock:
            row = self._db.execute("SELECT audio FROM requests WHERE device=? AND id=? AND status='completed'",
                                   (device, request_id)).fetchone()
            return row[0] if row else None

    def recover(self):
        with self._lock, self._db:
            self._db.execute("UPDATE requests SET status='queued' WHERE status='transcribing'")
            self._db.execute("""UPDATE requests SET status='uncertain',wav=NULL,
                error='Agent outcome requires verification; request was not replayed.',speech_status='unavailable'
                WHERE status IN ('processing','needs_confirmation')""")
            self._db.execute("UPDATE requests SET speech_status='failed' WHERE status='completed' AND speech_status='pending'")

    def expire(self, *, now=None):
        now = time.time() if now is None else now
        with self._lock, self._db:
            self._db.execute("""UPDATE requests SET status='failed',wav=NULL,transcript='',
                error='Audio expired before processing.',speech_status='unavailable'
                WHERE status='queued' AND created<?""", (now - 86400,))
            self._db.execute("UPDATE requests SET audio=NULL,speech_status='expired' WHERE audio IS NOT NULL AND updated<?",
                             (now - 86400,))
            self._db.execute("""UPDATE requests SET reply='',error='',transcript=''
                WHERE status IN ('completed','failed','uncertain','notified') AND updated<?""",
                (now - 7 * 86400,))
