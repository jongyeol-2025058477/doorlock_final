"""Shared JPEG frames and a framework-independent MJPEG response."""

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Condition, Event, Lock, Thread
from time import monotonic
from typing import Optional

from ._jpeg import complete_jpeg
from .picamera import Picamera2Backend

__all__ = ["CameraStream", "MjpegResponse", "Picamera2Backend"]

_LOG = logging.getLogger(__name__)
_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
_HISTORY_FRAMES = 128
_HISTORY_BYTES = 16 * 1024 * 1024


@dataclass
class _Frame:
    sequence: int
    arrived: float
    jpeg: Optional[bytes]
    _lock: Lock = field(default_factory=Lock)
    _valid: Optional[bool] = None

    def valid(self, width, height):
        # Only capture workers check the scan. Never hold the stream lock here.
        with self._lock:
            if self._valid is None:
                self._valid = complete_jpeg(self.jpeg, width, height)
            return self._valid


@dataclass
class MjpegResponse:
    status_code: int
    headers: dict
    body: "_MjpegBody"


class CameraStream:
    """Encode once per camera and share the latest JPEG across clients.

    Injected backends must return promptly from start() and close().
    """

    def __init__(
        self, backend=None, *, width=640, height=480, target_fps=10,
        frame_timeout=5.0, retry_delay=5.0
    ):
        self._backend = Picamera2Backend() if backend is None else backend
        self._width = width
        self._height = height
        self._target_fps = target_fps
        self._frame_timeout = frame_timeout
        self._retry_delay = retry_delay
        self._condition = Condition()
        self._lifecycle = Lock()
        self._stop = Event()
        self._worker = None
        self._attempt = None
        self._deadline = 0.0
        self._state = "unavailable"
        self._sensor = None
        self._frame = None
        self._sequence = 0
        self._history = deque()
        self._history_bytes = 0
        self._discarded_at = -math.inf
        self._discarded_sequence = 0
        self._closed_through = math.inf
        self._last_frame_at = None

    def start(self):
        """Start acquisition and retry in the background."""
        with self._lifecycle:
            if self._worker is not None:
                return
            with self._condition:
                # Previous service lifetimes and visits while stopped cannot
                # consume frames after a restart. A backend retry is different.
                self._closed_through = monotonic() if self._stop.is_set() else -math.inf
                self._stop.clear()
                self._state = "starting"
                self._sensor = None
                self._last_frame_at = None
            self._worker = Thread(target=self._run, name="pi-camera", daemon=True)
            self._worker.start()

    def close(self):
        """End all streams and wait for the worker to release the backend."""
        with self._lifecycle:
            self._stop.set()
            with self._condition:
                self._invalidate()
                self._history.clear()
                self._history_bytes = 0
                self._closed_through = math.inf
            if self._worker is not None:
                self._worker.join()
                self._worker = None

    def status(self):
        """Return a JSON-serializable snapshot for GET /api/camera."""
        with self._condition:
            self._expire_frame()
            return {
                "status": self._state,
                "sensor": self._sensor,
                "width": self._width,
                "height": self._height,
                "target_fps": self._target_fps,
                "last_frame_at": self._last_frame_at,
            }

    def open_mjpeg(self):
        """Return the HTTP status, headers, and closeable body for /camera.mjpg."""
        with self._condition:
            self._expire_frame()
            if self._state != "ready":
                return MjpegResponse(503, dict(_HEADERS), _MjpegBody(self, None))
            headers = {
                **_HEADERS,
                "Content-Type": "multipart/x-mixed-replace; boundary=FRAME",
            }
            return MjpegResponse(200, headers, _MjpegBody(self, self._attempt))

    def _remember(self, jpeg, arrived):
        self._sequence += 1
        self._history.append(_Frame(self._sequence, arrived, jpeg))
        self._history_bytes += len(jpeg or b"")
        while len(self._history) > _HISTORY_FRAMES or self._history_bytes > _HISTORY_BYTES:
            dropped = self._history.popleft()
            self._history_bytes -= len(dropped.jpeg or b"")
            self._discarded_at = dropped.arrived
            self._discarded_sequence = dropped.sequence

    def capture_after(self, received_monotonic: float) -> Optional[bytes]:
        """Return the first complete JPEG in (receipt, receipt + 2s], or None.

        Call on a capture worker with the serial read's monotonic timestamp.
        Concurrent visits can independently select the same frame.
        """
        if not math.isfinite(received_monotonic) or received_monotonic > monotonic():
            raise ValueError("expected a past monotonic timestamp")
        deadline = received_monotonic + 2.0
        checked = 0
        while True:
            with self._condition:
                self._expire_frame()
                if received_monotonic <= self._closed_through:
                    return None
                # Never substitute a later picture if an unchecked one was evicted.
                if received_monotonic < self._discarded_at and checked < self._discarded_sequence:
                    return None
                candidate = next((
                    frame for frame in self._history
                    if frame.sequence > checked and frame.arrived > received_monotonic
                ), None)
                if candidate is None:
                    remaining = deadline - monotonic()
                    # A disconnect before receipt does not disqualify a frame
                    # from the next attempt. Only a later marker ends this wait.
                    if remaining <= 0:
                        return None
                    self._condition.wait(remaining)
                    continue
                if candidate.jpeg is None or candidate.arrived > deadline:
                    return None

            if candidate.valid(self._width, self._height):
                with self._condition:
                    return candidate.jpeg if received_monotonic > self._closed_through else None
            checked = candidate.sequence

    def _invalidate(self):
        if self._attempt is not None:
            # An earlier valid frame remains eligible for a delayed request.
            # A request still waiting here cannot cross into the next attempt.
            self._remember(None, monotonic())
        self._attempt = None
        self._frame = None
        self._state = "unavailable"
        self._condition.notify_all()

    def _expire_frame(self):
        if self._attempt is not None and monotonic() >= self._deadline:
            self._invalidate()

    def _set_sensor(self, sensor):
        self._sensor = sensor
        _LOG.info(
            "Camera %s configured for %dx%d at %s fps",
            sensor, self._width, self._height, self._target_fps,
        )
        if self._frame is not None:
            self._state = "ready"

    def _publish(self, attempt, frame, *, sensor=None):
        with self._condition:
            if self._attempt is not attempt:
                return
            self._expire_frame()
            if self._attempt is not attempt:
                return
            if sensor is not None:
                self._set_sensor(sensor)
            elif frame is None:
                self._invalidate()
            else:
                arrived = monotonic()
                self._frame = bytes(frame)
                self._remember(self._frame, arrived)
                self._deadline = arrived + self._frame_timeout
                self._last_frame_at = datetime.now(timezone.utc).isoformat()
                if self._sensor is not None:
                    self._state = "ready"
                self._condition.notify_all()

    def _run(self):
        while not self._stop.is_set():
            with self._condition:
                if self._stop.is_set():
                    return
                attempt = self._attempt = object()
                self._deadline = monotonic() + self._frame_timeout
                self._state = "starting"
                self._sensor = None

            try:
                self._acquire(attempt)
            except Exception:
                _LOG.exception("Camera acquisition failed")
            finally:
                with self._condition:
                    self._invalidate()
                retry_at = monotonic() + self._retry_delay
                try:
                    self._backend.close()
                except Exception:
                    _LOG.exception("Camera cleanup failed")

            self._stop.wait(max(0, retry_at - monotonic()))

    def _acquire(self, attempt):
        sensor = self._backend.start(
            lambda frame, sensor=None: self._publish(attempt, frame, sensor=sensor),
            width=self._width,
            height=self._height,
            target_fps=self._target_fps,
        )
        with self._condition:
            self._expire_frame()
            if self._attempt is not attempt:
                return
            if sensor is not None:
                self._set_sensor(sensor)
            while self._attempt is attempt:
                self._condition.wait(max(0, self._deadline - monotonic()))
                self._expire_frame()
            if not self._stop.is_set():
                _LOG.warning("Camera stream ended or stopped producing JPEG frames")


class _MjpegBody:
    def __init__(self, camera, attempt):
        self._camera = camera
        self._attempt = attempt
        self._sequence = -1

    def __iter__(self):
        return self

    def __next__(self):
        camera = self._camera
        with camera._condition:
            while self._attempt is not None:
                camera._expire_frame()
                if self._attempt is not camera._attempt:
                    self._attempt = None
                    return b"--FRAME--\r\n"
                if self._sequence != camera._sequence:
                    self._sequence = camera._sequence
                    jpeg = camera._frame
                    break
                camera._condition.wait(max(0, camera._deadline - monotonic()))
            else:
                raise StopIteration

        return (
            b"--FRAME\r\nContent-Type: image/jpeg\r\nContent-Length: "
            + str(len(jpeg)).encode("ascii") + b"\r\n\r\n" + jpeg + b"\r\n"
        )

    def close(self):
        with self._camera._condition:
            self._attempt = None
            self._camera._condition.notify_all()
