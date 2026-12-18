"""Run native camera operations and write JPEGs to the parent process."""

import json
import os
import sys
from io import BufferedIOBase
from threading import Event


class _JpegOutput(BufferedIOBase):
    def __init__(self, publish):
        self._publish = publish

    def write(self, frame):
        self._publish(bytes(frame))
        return len(frame)


class _Picamera2Device:
    """Open the first camera, or select an exact libcamera Id with camera_id."""

    def __init__(self, camera_id=None):
        self._camera_id = camera_id
        self._camera = None
        self._encoder_started = False

    def start(self, publish, *, width, height, target_fps):
        from picamera2 import Picamera2
        from picamera2.encoders import JpegEncoder
        from picamera2.outputs import FileOutput

        cameras = Picamera2.global_camera_info()
        selected = next(
            ((index, info) for index, info in enumerate(cameras)
             if self._camera_id in (None, info["Id"])),
            None,
        )
        if selected is None:
            raise RuntimeError(f"No matching Pi camera (Id={self._camera_id!r})")

        # Picamera2 translates the sorted list index to libcamera's Num.
        index, info = selected
        camera = self._camera = Picamera2(camera_num=index)
        configuration = camera.create_video_configuration(
            main={"size": (width, height), "format": "RGB888"},
            controls={"FrameRate": target_fps},
            display=None,
        )
        camera.configure(configuration)
        if camera.camera_configuration()["main"]["size"] != (width, height):
            raise RuntimeError("Picamera2 adjusted the configured JPEG dimensions")
        camera.start_encoder(JpegEncoder(), FileOutput(_JpegOutput(publish)))
        self._encoder_started = True
        camera.start()
        return info["Model"]

    def close(self):
        camera, self._camera = self._camera, None
        if camera is None:
            return
        try:
            if self._encoder_started:
                try:
                    camera.stop()
                finally:
                    camera.stop_encoder()
        finally:
            self._encoder_started = False
            camera.close()


def _run(camera_id, width, height, target_fps):
    # Preserve the binary pipe before redirecting native/library stdout to the
    # normal logs. Only this function and the JPEG callback write to the pipe.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as pipe:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        streaming = Event()

        def publish(jpeg):
            if streaming.is_set():
                pipe.write(len(jpeg).to_bytes(4, "big"))
                pipe.write(jpeg)
                pipe.flush()

        device = _Picamera2Device(camera_id)
        try:
            sensor = device.start(publish, width=width, height=height, target_fps=target_fps)
            pipe.write(json.dumps(sensor).encode("utf-8") + b"\n")
            pipe.flush()
            streaming.set()
            sys.stdin.buffer.read(1)
        finally:
            device.close()


if __name__ == "__main__":
    _run(*json.loads(sys.argv[1]))
