"""SQLite storage shared by the HTTP and serial workers."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Condition
from time import monotonic

from pi.serial_link import LinkEvent, State


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def utc_text(value):
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (
    web_id TEXT PRIMARY KEY, target TEXT NOT NULL, requested_at TEXT NOT NULL,
    rid TEXT UNIQUE, tx_frame TEXT, sent_frame TEXT, rx_frame TEXT, received_at TEXT,
    outcome TEXT NOT NULL, effect TEXT, result_state TEXT, error_reason TEXT,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON commands(outcome)
    WHERE outcome = 'pending';
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, source TEXT NOT NULL,
    state TEXT, received_at TEXT, recorded_at TEXT NOT NULL, frame TEXT,
    web_id TEXT REFERENCES commands(web_id), rid TEXT, effect TEXT, reason TEXT,
    label TEXT, serial_status TEXT NOT NULL, current_state TEXT
);
CREATE INDEX IF NOT EXISTS history_seq ON events(seq) WHERE label IS NOT NULL;
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL, visit_sequence INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('MOTION', 'DOORBELL')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'ready', 'failed'))
);
CREATE INDEX IF NOT EXISTS visit_order ON visits(received_at, id);
"""

_COMMAND = """
SELECT web_id, target, outcome AS status, result_state AS state, effect, error_reason AS error
FROM commands WHERE web_id = ?
"""


class StorageUnavailable(Exception):
    """The event recorder has not finished recovering."""


class VisitFeed:
    """Only unsent live calls belong to this SSE connection, never to history."""

    def __init__(self):
        self.connected_at = monotonic()
        self.calls = []
        self.revision = None

    def take(self, visits, revision):
        calls, self.calls = self.calls, []
        live = set(calls)
        completed = [row for row in visits if row["id"] in live and row["status"] != "pending"]
        if completed:
            # At least two changes (registration and result) occurred since
            # the previous delivery. Leave the latest revision for the result
            # so the next poll runs immediately, without repeating the call.
            revision -= 1
            for row in completed:
                row["status"] = "pending"
        self.revision = revision
        return {"visits": visits, "doorbells": calls, "revision": revision}


class Store:
    def __init__(self, path):
        self.changed = Condition()
        self.storage_status = "ready"
        self.visit_revision = 0
        self._feeds = set()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(_SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        with self.changed, self.db:
            self.db.execute("BEGIN")
            yield
        if write:
            self.wake()

    def wake(self):
        with self.changed:
            self.changed.notify_all()

    def close(self):
        with self.changed:
            self.db.close()

    def mark_unavailable(self):
        with self.changed:
            if self.storage_status == "unavailable":
                return False
            self.storage_status = "unavailable"
            self.changed.notify_all()
            return True

    def restore_if_writable(self):
        with self.changed:
            if self.storage_status == "ready":
                return
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
            self.storage_status = "ready"
            self.changed.notify_all()

    def recover(self):
        with self.transaction(write=True):
            self.db.execute("UPDATE visits SET status = 'failed' WHERE status = 'pending'")
            self.db.execute(
                """UPDATE commands SET outcome = 'unknown', finished_at = ?,
                   error_reason = 'web_restart' WHERE outcome = 'pending'""",
                (utc_now(),),
            )
            if self._current()["state"] is not None:
                self._append(LinkEvent("UNKNOWN", None, reason="web_restart"))

    def _command(self, web_id):
        row = self.db.execute(_COMMAND, (web_id,)).fetchone()
        return dict(row) if row else None

    def command(self, web_id):
        with self.transaction():
            return self._command(web_id)

    def reserve(self, web_id, target):
        with self.transaction(write=True):
            existing = self._command(web_id)
            if existing:
                return existing, False
            self._require_writable()
            busy = self._busy()
            self.db.execute(
                """INSERT INTO commands
                   (web_id, target, requested_at, outcome, error_reason, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (web_id, target, utc_now(), "busy" if busy else "pending",
                 "request_in_progress" if busy else None, utc_now() if busy else None),
            )
            return self._command(web_id), not busy

    def before_send(self, web_id, rid, frame):
        with self.transaction(write=True):
            self._require_writable()
            self.db.execute(
                "UPDATE commands SET rid = ?, tx_frame = ? WHERE web_id = ?",
                (rid, frame, web_id),
            )

    def _require_writable(self):
        if self.storage_status != "ready":
            raise StorageUnavailable

    def finish(self, web_id, result):
        with self.transaction(write=True):
            self.db.execute(
                """UPDATE commands
                   SET rid = coalesce(rid, ?), sent_frame = ?, rx_frame = ?, received_at = ?,
                       outcome = ?, effect = ?, result_state = ?, error_reason = ?, finished_at = ?
                   WHERE web_id = ? AND outcome = 'pending'""",
                (result.rid, result.sent_frame, result.received_frame, utc_text(result.received_at),
                 result.status, result.effect, result.state, result.error, utc_now(), web_id),
            )

    def record(self, event):
        with self.transaction(write=True):
            self._append(event)

    def begin_visit(self, event):
        # The single FIFO consumer assigns permanent IDs in receipt order,
        # including across restarts where the link sequence starts over.
        with self.changed:
            with self.transaction():
                visit_id = self.db.execute(
                    """INSERT INTO visits(received_at, visit_sequence, kind, status)
                       VALUES (?, ?, ?, 'pending')""",
                    (utc_text(event.received_at), event.visit_sequence, event.kind),
                ).lastrowid
                oldest = self.db.execute(
                    "SELECT id FROM visits ORDER BY id DESC LIMIT 1 OFFSET 100"
                ).fetchone()
                expired = oldest["id"] if oldest else None
                if expired is not None:
                    self.db.execute("DELETE FROM visits WHERE id = ?", (expired,))
            if event.kind == "DOORBELL":
                for feed in self._feeds:
                    # A database retry can commit a pre-connection call much later.
                    if event.received_monotonic > feed.connected_at:
                        feed.calls.append(visit_id)
            self._visits_changed()
            return visit_id, expired

    def _visits_changed(self):
        self.visit_revision += 1
        self.changed.notify_all()

    def visits(self):
        with self.changed:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM visits ORDER BY received_at DESC, id DESC"
            )]

    def finish_visit(self, visit_id, saved):
        with self.changed:
            with self.transaction():
                updated = self.db.execute(
                    "UPDATE visits SET status = ? WHERE id = ? AND status = 'pending'",
                    ("ready" if saved else "failed", visit_id),
                ).rowcount
            if updated:
                self._visits_changed()
            return bool(updated)

    def photo_ready(self, visit_id):
        with self.changed:
            return self.db.execute(
                "SELECT 1 FROM visits WHERE id = ? AND status = 'ready'", (visit_id,),
            ).fetchone() is not None

    def _append(self, event):
        current = self._current()["state"]
        if event.kind in {"STATE", "OK"} or (event.kind == "KEYPAD" and current is not None):
            current = event.state
        elif event.kind == "UNKNOWN":
            current = None

        source, label, web_id = "SERIAL", None, None
        if event.kind == "KEYPAD":
            source, label = "KEYPAD", "문 열림"
        elif event.kind == "OK":
            source = "REMOTE"
            if event.effect == "CHANGED":
                label = "문 열림" if event.state == State.UNLOCKED else "문 닫힘"
        if event.rid is not None:
            request = self.db.execute(
                "SELECT web_id FROM commands WHERE rid = ?", (event.rid,),
            ).fetchone()
            if request:
                web_id = request["web_id"]

        self.db.execute(
            """INSERT INTO events (kind, source, state, received_at, recorded_at, frame, web_id,
               rid, effect, reason, label, serial_status, current_state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (event.kind, source, event.state, utc_text(event.received_at), utc_now(), event.frame,
             web_id, event.rid, event.effect, event.reason, label,
             "ready" if current is not None else "unavailable", current),
        )

    def _current(self):
        row = self.db.execute(
            """SELECT seq AS cursor, serial_status, current_state AS state
               FROM events ORDER BY seq DESC LIMIT 1"""
        ).fetchone()
        return dict(row) if row else {"cursor": 0, "serial_status": "unavailable", "state": None}

    def _busy(self):
        return self.db.execute(
            "SELECT 1 FROM commands WHERE outcome = 'pending'"
        ).fetchone() is not None

    def snapshot(self):
        with self.transaction():
            return {**self._availability(), "history": self._history(None, 50)[0],
                    "visits": self.visits()}

    def _availability(self):
        current = self._current()
        if self.storage_status == "unavailable":
            current.update(serial_status="unavailable", state=None)
        return {**current, "busy": self._busy(), "storage_status": self.storage_status}

    def _history(self, before, limit):
        rows = self.db.execute(
            """SELECT * FROM events WHERE label IS NOT NULL AND (? IS NULL OR seq < ?)
               ORDER BY seq DESC LIMIT ?""",
            (before, before, limit + 1),
        ).fetchall()
        return [dict(row) for row in reversed(rows[:limit])], len(rows) > limit

    def history(self, before, limit):
        with self.transaction():
            rows, more = self._history(before, limit)
            return {"history": rows, "has_more": more}

    def _events(self, after):
        return self.db.execute(
            "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT 100", (after,),
        ).fetchall()

    @contextmanager
    def visit_feed(self):
        with self.changed:
            feed = VisitFeed()
            self._feeds.add(feed)
        try:
            yield feed
        finally:
            with self.changed:
                self._feeds.remove(feed)

    def updates(self, after, stop, wait, last_storage, feed):
        with self.changed:
            rows = self._events(after)
            if (not rows and wait > 0 and last_storage == self.storage_status
                    and feed.revision == self.visit_revision and not stop.is_set()):
                self.changed.wait(wait)
                rows = self._events(after)
            visits = None
            # During state replay the initial ready event has not yet been sent.
            if feed.revision != self.visit_revision and (feed.revision is not None or not rows):
                visits = feed.take(self.visits(), self.visit_revision)
            return [dict(row) for row in rows], self._availability(), visits
