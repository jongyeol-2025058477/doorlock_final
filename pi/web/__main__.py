"""Run a single Pi web process behind Tailscale Serve."""

import argparse
import logging
import signal
from pathlib import Path
from urllib.parse import urlsplit

from pi.camera import CameraStream, Picamera2Backend
from pi.serial_link import SerialLink

from .server import DoorlockServer


def https_origin(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or f"https://{url.netloc}" != value or url.netloc != url.netloc.lower()):
        raise argparse.ArgumentTypeError("use the lowercase HTTPS origin without a trailing slash")
    return value


def stop(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial-port", required=True)
    parser.add_argument("--camera-id", help="libcamera ID when selecting one of several cameras")
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--origin", required=True, type=https_origin)
    parser.add_argument("--debug", action="store_true", help="log HTTP requests and serial diagnostics")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)
    args.database.parent.mkdir(parents=True, exist_ok=True)
    camera = CameraStream(Picamera2Backend(camera_id=args.camera_id))
    with DoorlockServer(SerialLink(args.serial_port), camera, args.database, args.origin) as server:
        signal.signal(signal.SIGTERM, stop)
        logging.info("Pi web listening on http://127.0.0.1:8000 for %s", args.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
