"""Local visit files and a bounded queue independent of command processing."""

import logging
import os
from collections import OrderedDict
from pathlib import Path
from threading import Condition, Event, Thread

_LOG = logging.getLogger(__name__)


class Photos:
    def __init__(self, database):
        self.directory = Path(str(database) + ".photos")
        self.cleanup_due = Event()

    def remove(self, visit_id):
        try:
            if not self.directory.is_symlink():
                (self.directory / f"{visit_id}.jpg").unlink(missing_ok=True)
        except OSError:
            _LOG.warning("Could not remove expired visit photo %s", visit_id)
            self.cleanup_due.set()

    def cleanup(self, store):
        # List files first. Any new file already has a committed pending row.
        try:
            if self.directory.is_symlink():
                return
            files = list(self.directory.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError:
            _LOG.warning("Could not list visit photos")
            self.cleanup_due.set()
            return
        active = {row["id"] for row in store.visits() if row["status"] != "failed"}
        for path in files:
            name = path.stem
            if (path.suffix == ".jpg" and name.isascii() and name.isdecimal()
                    and len(name) <= 19 and int(name) not in active):
                self.remove(int(name))

    def save(self, visit_id, jpeg):
        path = self.directory / f"{visit_id}.jpg"
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            if self.directory.is_symlink():
                return False
            # A partial file is never served. Publication is the DB commit.
            with path.open("xb") as file:
                file.write(jpeg)
                file.flush()
                os.fsync(file.fileno())
            return True
        except OSError:
            _LOG.warning("Could not save visit photo %s", visit_id)
            self.remove(visit_id)
            return False

    def read(self, store, visit_id):
        if not store.photo_ready(visit_id):
            return None
        path = self.directory / f"{visit_id}.jpg"
        try:
            if self.directory.is_symlink() or path.is_symlink() or not path.is_file():
                return None
            data = path.read_bytes()
        except OSError:
            return None
        return data if store.photo_ready(visit_id) else None


class CaptureQueue:
    def __init__(self, store, camera, photos, persist):
        self.store = store
        self.camera = camera
        self.photos = photos
        self.persist = persist
        self.changed = Condition()
        self.pending = OrderedDict()
        self.closed = False
        self.workers = [Thread(target=self._run, name=f"visit-{n}") for n in range(2)]
        self.cleaner = Thread(target=self._clean, name="visit-cleanup")
        self.stopping = Event()

    def start(self):
        self.photos.cleanup(self.store)
        self.cleaner.start()
        for worker in self.workers:
            worker.start()

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()
        for worker in self.workers:
            if worker.ident is not None:
                worker.join()
        if self.cleaner.ident is not None:
            self.stopping.set()
            self.photos.cleanup_due.set()
            self.cleaner.join()

    def _clean(self):
        # Eviction cannot wait behind two outstanding camera requests.
        while self.photos.cleanup_due.wait():
            self.photos.cleanup_due.clear()
            self.persist(self.photos.cleanup, self.store)
            if self.stopping.wait(0.5):
                return

    def submit(self, event):
        visit_id, expired = self.store.begin_visit(event)
        with self.changed:
            self.pending[visit_id] = event.received_monotonic
            if expired is not None:
                self.pending.pop(expired, None)
                self.photos.cleanup_due.set()
            self.changed.notify()

    def _run(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closed or self.pending)
                if not self.pending:
                    return
                job = self.pending.popitem(last=False)
            self._capture(*job)

    def _capture(self, visit_id, received):
        try:
            jpeg = self.camera.capture_after(received)
        except Exception:
            _LOG.exception("Could not capture visit %s", visit_id)
            jpeg = None
        saved = bool(jpeg) and self.photos.save(visit_id, jpeg)
        self.persist(self._finish, visit_id, saved)

    def _finish(self, visit_id, saved):
        updated = self.store.finish_visit(visit_id, saved)
        if not updated or not saved:
            # Eviction can race the write. A cleanup retry can also have
            # skipped a failed file while the DB still showed it as pending.
            self.photos.remove(visit_id)
