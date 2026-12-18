"""Serve the mobile UI, MJPEG, and durable doorlock events on loopback."""

import json
import logging
import sqlite3
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from pi.serial_link import CommandResult, State

from .photos import CaptureQueue, Photos
from .store import Store, StorageUnavailable

_LOG = logging.getLogger(__name__)
_STATIC = Path(__file__).with_name("static")
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class DoorlockServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, serial_link, camera, database, origin, *, port=8000, heartbeat=10):
        super().__init__(("127.0.0.1", port), Handler)
        try:
            self.store = Store(database)
        except Exception:
            self.server_close()
            raise
        self.link = serial_link
        self.camera = camera
        self._camera_lock = Lock()
        self._stream_revision = 0
        self.origin = origin
        self.heartbeat = heartbeat
        self.stopping = Event()
        self.recorder_stopping = Event()
        self.results = SimpleQueue()
        self.photos = Photos(database)
        self.captures = CaptureQueue(self.store, camera, self.photos, self._persist)
        self.consumer = Thread(target=self._record_serial, name="doorlock-recorder")

    def __enter__(self):
        try:
            self.store.recover()
            self.captures.start()
            self.consumer.start()
            self.link.start()
            self.camera.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.stopping.set()
        self.store.wake()
        self.camera.close()
        self.server_close()
        self.link.close()
        if self.consumer.ident is not None:
            self.recorder_stopping.set()
            self.consumer.join()
        self.captures.close()
        self.store.close()

    def _record_serial(self):
        while True:
            event = self._next_event()
            if event is not None and not self._record_event(event):
                return
            try:
                web_id, result = self.results.get_nowait()
            except Empty:
                if event is None:
                    if self.recorder_stopping.is_set():
                        return
                    try:
                        self.store.restore_if_writable()
                    except sqlite3.Error:
                        continue
            else:
                # The link queues OK/UNKNOWN before completing its Future. This
                # sole consumer must commit that FIFO prefix before publishing
                # the result. Later arrivals cannot prolong this finite batch.
                for _ in range(self.link.events.qsize()):
                    if not self._record_event(self.link.events.get_nowait()):
                        return
                if not self._persist(self.store.finish, web_id, result):
                    return

    def _record_event(self, event):
        visit = event.kind in {"MOTION", "DOORBELL"}
        return self._persist(self.captures.submit if visit else self.store.record, event)

    def _next_event(self):
        try:
            return self.link.events.get(timeout=0.05)
        except Empty:
            return None

    def _persist(self, write, *args):
        while True:
            try:
                write(*args)
                return True
            except sqlite3.Error:
                self.storage_failed()
                if self.recorder_stopping.wait(0.1):
                    _LOG.error("SQLite still unavailable during shutdown; queued writes could not finish")
                    return False

    def storage_failed(self):
        if self.store.mark_unavailable():
            _LOG.exception("SQLite unavailable; remote controls suspended")

    def _before_send(self, web_id, rid, frame):
        try:
            self.store.before_send(web_id, rid, frame)
        except sqlite3.Error:
            self.storage_failed()
            raise

    def camera_status(self):
        with self._camera_lock:
            return {**self.camera.status(), "stream_revision": self._stream_revision}

    def open_video(self):
        with self._camera_lock:
            return self._stream_revision, self.camera.open_mjpeg()

    def video_ended(self, revision):
        with self._camera_lock:
            if revision == self._stream_revision:
                self._stream_revision += 1

    def submit(self, web_id, target):
        command, should_send = self.store.reserve(web_id, target)
        if should_send:
            try:
                pending = self.link.submit(
                    target, before_send=partial(self._before_send, web_id),
                )
            except Exception:
                _LOG.exception("Could not submit Uno command")
                self.results.put((web_id, CommandResult("unknown", target, error="submit_failed")))
            else:
                pending.add_done_callback(lambda result: self.results.put((web_id, result.result())))
        return command


def integer(value, *, minimum=0, maximum=2**63 - 1):
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValueError("an unsigned integer is required")
    number = int(value)
    if not minimum <= number <= maximum:
        raise ValueError("number outside range")
    return number


def web_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("UUID required")
    return str(UUID(value))


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        _LOG.debug(format, *args)

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass

    def _headers(self, status, headers=()):
        self.send_response(status)
        defaults = {
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "same-origin",
        }
        for name, value in {**defaults, **dict(headers)}.items():
            self.send_header(name, value)
        self.end_headers()

    def _body(self, status, content_type, body):
        self._headers(status, {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
        })
        self.wfile.write(body)

    def _json(self, status, payload):
        self._body(status, "application/json; charset=utf-8", json.dumps(payload).encode())

    def _error(self, status, code):
        self._json(status, {"error": code})

    def do_GET(self):
        try:
            self._get()
        except sqlite3.Error:
            self.server.storage_failed()
            self._error(503, "storage_unavailable")

    def _get(self):
        url = urlsplit(self.path)
        path = url.path
        if path in {"/api/visits", "/api/snapshot", "/api/events"} or path.startswith("/api/visits/"):
            origins = self.headers.get_all("Origin")
            if origins and origins != [self.server.origin]:
                self._error(403, "invalid_origin")
                return
        if path in _ASSETS:
            filename, content_type = _ASSETS[path]
            self._body(200, content_type, (_STATIC / filename).read_bytes())
        elif path == "/api/camera":
            self._json(200, self.server.camera_status())
        elif path == "/camera.mjpg":
            revision, stream = self.server.open_video()
            try:
                self._headers(stream.status_code, stream.headers)
                for chunk in stream.body:
                    self.wfile.write(chunk)
                if stream.status_code == 200:
                    self.server.video_ended(revision)
            finally:
                stream.body.close()
        elif path == "/api/snapshot":
            self._json(200, self.server.store.snapshot())
        elif path == "/api/visits":
            self._json(200, {"visits": self.server.store.visits()})
        elif path.startswith("/api/visits/"):
            try:
                visit_id = integer(path.split("/")[3], minimum=1)
            except ValueError:
                visit_id = None
            data = None
            if visit_id and path == f"/api/visits/{visit_id}/photo":
                data = self.server.photos.read(self.server.store, visit_id)
            if data is None:
                self._error(404, "not_found")
            else:
                self._body(200, "image/jpeg", data)
        elif path.startswith("/api/commands/"):
            try:
                command = self.server.store.command(web_uuid(path.rsplit("/", 1)[1]))
            except ValueError:
                command = None
            if command is None or path.count("/") != 3:
                self._error(404, "not_found")
            else:
                self._json(200, command)
        elif path in {"/api/history", "/api/events"}:
            self._query(path, parse_qs(url.query, keep_blank_values=True))
        else:
            self._error(404, "not_found")

    def _query(self, path, query):
        if path == "/api/history":
            try:
                before = integer(query["before"][0]) if "before" in query else None
                limit = integer(query.get("limit", ["50"])[0], minimum=1, maximum=50)
            except ValueError:
                self._error(400, "invalid_query")
                return
            self._json(200, self.server.store.history(before, limit))
            return
        try:
            after = integer(self.headers.get("Last-Event-ID") or query.get("after", ["0"])[0])
        except ValueError:
            self._error(400, "invalid_cursor")
            return
        with self.server.store.visit_feed() as feed:
            self._events(after, feed)

    def _events(self, after, feed):
        self._headers(200, {
            "Content-Type": "text/event-stream; charset=utf-8",
            "X-Accel-Buffering": "no",
        })
        ready = False
        last_storage = None
        next_heartbeat = monotonic() + self.server.heartbeat
        while not self.server.stopping.is_set():
            wait = max(0, next_heartbeat - monotonic()) if ready else 0
            try:
                events, current, visits = self.server.store.updates(
                    after, self.server.stopping, wait, last_storage, feed,
                )
            except sqlite3.Error:
                self.server.storage_failed()
                self._sse("storage", {"storage_status": "unavailable", "busy": True})
                return
            storage = current["storage_status"]
            if ready and storage == "unavailable" and storage != last_storage:
                self._sse("storage", current)
            for event in events:
                after = event["seq"]
                self._sse("state", event, after)
            caught_up = after >= current["cursor"]
            if ready and caught_up and storage == "ready" and storage != last_storage:
                self._sse("storage", current)
            if caught_up or storage == "unavailable":
                last_storage = storage
            if visits is not None:
                if ready:
                    self._sse("visits", visits)
                else:
                    self._sse("ready", {**current, **visits})
                    ready = True
            if ready and caught_up and monotonic() >= next_heartbeat:
                self._sse("heartbeat", current)
                next_heartbeat = monotonic() + self.server.heartbeat

    def _sse(self, name, payload, seq=None):
        event_id = f"id: {seq}\n" if seq is not None else ""
        self.wfile.write(f"{event_id}event: {name}\ndata: {json.dumps(payload)}\n\n".encode())

    def do_POST(self):
        if self.path != "/api/commands":
            self._error(404, "not_found")
            return
        if self.headers.get_all("Origin") != [self.server.origin]:
            self._error(403, "invalid_origin")
            return
        if self.headers.get_content_type() != "application/json":
            self._error(415, "json_required")
            return
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError("one Content-Length is required")
            length = integer(self.headers["Content-Length"], minimum=1, maximum=1024)
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("JSON object required")
            web_id = web_uuid(request.get("web_id"))
            target = State(request.get("target"))
        except ValueError:
            self._error(400, "invalid_command")
            return
        try:
            command = self.server.submit(web_id, target)
        except StorageUnavailable:
            self._error(503, "storage_unavailable")
            return
        except sqlite3.Error:
            self.server.storage_failed()
            self._error(503, "storage_unavailable")
            return
        if command["target"] != target:
            self._error(409, "target_conflict")
        else:
            self._json(202 if command["status"] == "pending" else 200, command)
