"""Supervise Picamera2 without blocking the web process on native calls."""

import json
import logging
import subprocess
import sys
from pathlib import Path
from threading import Thread

_LOG = logging.getLogger(__name__)
_CAPTURE_SCRIPT = Path(__file__).with_name("_capture.py")
_EXIT_TIMEOUT = 0.5
_MAX_JPEG_BYTES = 16 * 1024 * 1024


class Picamera2Backend:
    """Capture from the first camera or select an exact libcamera Id."""

    def __init__(self, camera_id=None):
        self._camera_id = camera_id
        self._process = None
        self._reader = None

    def start(self, publish, *, width, height, target_fps):
        if self._process is not None:
            if self._process.poll() is None:
                raise RuntimeError("Previous Picamera2 process has not been reaped")
            self.close()

        settings = json.dumps([self._camera_id, width, height, target_fps])
        self._process = subprocess.Popen(
            [sys.executable, "-B", str(_CAPTURE_SCRIPT), settings],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        reader = Thread(
            target=self._read_frames, args=(self._process.stdout, publish),
            name="pi-camera-jpegs", daemon=True,
        )
        try:
            reader.start()
        except RuntimeError:
            self._process.stdout.close()
            raise
        self._reader = reader

    @staticmethod
    def _read_frames(pipe, publish):
        # Only this reader can block on partial input. The camera worker owns
        # the deadline and can kill the child while the reader is in read().
        try:
            with pipe:
                line = pipe.readline(1024)
                if not line:
                    return
                sensor = json.loads(line)
                if not isinstance(sensor, str):
                    raise ValueError("Invalid sensor name from camera process")
                publish(None, sensor=sensor)
                while length := pipe.read(4):
                    size = int.from_bytes(length, "big")
                    if len(length) != 4 or not 0 < size <= _MAX_JPEG_BYTES:
                        raise ValueError("Invalid JPEG length from camera process")
                    jpeg = pipe.read(size)
                    if len(jpeg) != size:
                        raise ValueError("Truncated JPEG from camera process")
                    publish(jpeg)
        except (OSError, ValueError):
            _LOG.exception("Camera frame pipe failed")
        finally:
            publish(None)

    def close(self):
        process = self._process
        if process is None:
            return
        # EOF requests normal native cleanup. Kill a stuck child, and keep
        # the handle if the OS has not reaped it before the second deadline.
        process.stdin.close()
        try:
            process.wait(timeout=_EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            _LOG.warning("Picamera2 process did not exit after EOF; killing it")
            process.kill()
            process.wait(timeout=_EXIT_TIMEOUT)

        if self._reader is not None:
            self._reader.join(timeout=_EXIT_TIMEOUT)
        self._process = None
        self._reader = None
