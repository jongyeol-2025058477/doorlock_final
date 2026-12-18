"""A single worker owns the serial port and orders replies and state events."""

from __future__ import annotations

import logging
import math
import secrets
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from queue import SimpleQueue
from typing import Callable, Optional, Protocol, Union

from .protocol import LineReceiver, Reply, State

_LOG = logging.getLogger(__name__)
_MAX_SEQUENCE = 0xFFFFFFFF
_READ_SIZE = 256
BeforeSend = Callable[[str, str], None]


class _SerialPort(Protocol):
    timeout: float
    write_timeout: float

    @property
    def in_waiting(self) -> int: ...
    def read(self, size: int) -> bytes: ...
    def write(self, data: bytes) -> int: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class CommandResult:
    status: str
    target: State
    state: Optional[State] = None
    rid: Optional[str] = None
    effect: Optional[str] = None
    error: Optional[str] = None
    sent_frame: Optional[str] = None
    received_frame: Optional[str] = None
    received_at: Optional[datetime] = None


@dataclass(frozen=True)
class LinkEvent:
    kind: str
    state: Optional[State]
    received_at: Optional[datetime] = None
    frame: Optional[str] = None
    rid: Optional[str] = None
    effect: Optional[str] = None
    reason: Optional[str] = None
    received_monotonic: Optional[float] = None
    visit_sequence: Optional[int] = None


@dataclass
class _Command:
    target: State
    future: Future[CommandResult]
    before_send: Optional[BeforeSend]
    rid: Optional[str] = None
    sent_frame: Optional[str] = None
    deadline: Optional[float] = None


class SerialLink:
    """Run the USB serial link in one worker thread."""

    def __init__(
        self,
        port: Optional[str] = None,
        *,
        serial_factory: Optional[Callable[[], _SerialPort]] = None,
        reply_timeout: float = 2.0,
        retry_interval: float = 1.0,
    ) -> None:
        if port is None and serial_factory is None:
            raise ValueError("port or serial_factory is required")
        if not all(math.isfinite(value) and value > 0 for value in (reply_timeout, retry_interval)):
            raise ValueError("timeouts must be finite and positive")
        self.events: SimpleQueue[LinkEvent] = SimpleQueue()
        self._port_name = port
        self._factory = serial_factory
        self._reply_timeout = reply_timeout
        self._retry_interval = retry_interval
        self._poll_timeout = min(0.05, reply_timeout, retry_interval)
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: Optional[State] = None
        self._command: Optional[_Command] = None

        # Only the worker touches transport and wire state.
        self._port = None
        self._receiver = LineReceiver()
        self._visit_sequence = 0
        self._session = ""
        self._sequence = 0
        self._sync_rid: Optional[str] = None
        self._sync_deadline: Optional[float] = None
        self._retry_at = 0.0

    @property
    def state(self) -> Optional[State]:
        with self._lock:
            return self._state

    def start(self) -> None:
        with self._lock:
            if self._stopping.is_set():
                raise RuntimeError("serial link has been closed")
            if self._thread is None:
                if self._factory is None:
                    self._factory = self._serial_factory()
                self._thread = threading.Thread(target=self._run, name="uno-serial", daemon=True)
                self._thread.start()

    def close(self) -> None:
        with self._lock:
            self._stopping.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def submit(
        self, target: Union[State, str], *, before_send: Optional[BeforeSend] = None,
    ) -> Future[CommandResult]:
        target = State(target)
        future: Future[CommandResult] = Future()
        with self._lock:
            if self._state is None or self._stopping.is_set():
                result = CommandResult("unknown", target, error="serial_unavailable")
            elif self._command is not None:
                result = CommandResult("busy", target, self._state, error="request_in_progress")
            elif self._sequence == _MAX_SEQUENCE:
                result = CommandResult("unknown", target, error="serial_unavailable")
            else:
                future.set_running_or_notify_cancel()
                self._command = _Command(target, future, before_send)
                return future
        future.set_result(result)
        return future

    def _serial_factory(self) -> Callable[[], _SerialPort]:
        from serial import Serial

        return lambda: Serial(
            self._port_name, baudrate=9600, bytesize=8, parity="N", stopbits=1,
            xonxoff=False, rtscts=False, dsrdtr=False,
            timeout=self._poll_timeout, write_timeout=self._reply_timeout,
        )

    def _run(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    self._step()
                except OSError as exc:
                    _LOG.debug("Uno serial I/O failed: %s", exc)
                    self._invalidate("serial_io_error", self._retry_interval)
                    self._close_port()
        finally:
            self._invalidate("link_closed")
            self._close_port()

    def _step(self) -> None:
        now = time.monotonic()
        if self._port is None:
            if now < self._retry_at:
                self._stopping.wait(self._retry_at - now)
                return
            self._port = self._factory()
            self._port.timeout = self._poll_timeout
            self._port.write_timeout = self._reply_timeout

        with self._lock:
            command = self._command
        deadline = command.deadline if command is not None else self._sync_deadline
        timeout = self._poll_timeout
        if deadline is not None:
            timeout = min(timeout, max(0.0, deadline - time.monotonic()))
        if self._port.timeout != timeout:
            self._port.timeout = timeout
        self._read_input(min(self._port.in_waiting, _READ_SIZE) or 1)

        if self._stopping.is_set():
            return
        with self._lock:
            state, command = self._state, self._command
        if state is None:
            if self._sync_rid is None and time.monotonic() >= self._retry_at:
                self._synchronize()
        elif command is not None and command.deadline is None:
            self._send(command)
        elif command is None and self._sequence == _MAX_SEQUENCE:
            self._invalidate("sequence_exhausted")

    def _read_input(self, size: int) -> int:
        data = self._port.read(size)
        received = time.monotonic()
        received_at = datetime.now(timezone.utc)
        self._expire(received)
        for reply in self._receiver.feed(data):
            self._receive(reply, received_at, received)
        return len(data)

    def _synchronize(self) -> None:
        # A new session on the same port does not end an incoming line.
        self._session = f"{secrets.randbits(64):016X}"
        self._sequence = 0
        self._sync_rid = f"{self._session}:00000000"
        self._sync_deadline = self._write(f"!\nGET {self._sync_rid}\n")

    def _send(self, command: _Command) -> None:
        self._sequence += 1
        command.rid = f"{self._session}:{self._sequence:08X}"
        frame = f"SET {command.rid} {command.target.value}"
        if command.before_send is not None:
            try:
                command.before_send(command.rid, frame)
            except Exception:
                _LOG.exception("Could not record Uno command before sending")
                self._finish("unknown", "before_send_failed")
                return
        # BOOT may have arrived during before_send, or behind the first read chunk.
        remaining = self._port.in_waiting
        while remaining and not self._stopping.is_set():
            count = self._read_input(min(remaining, _READ_SIZE))
            if not count:
                break
            remaining -= count
        with self._lock:
            if self._command is not command or self._stopping.is_set():
                return
        command.deadline = self._write(f"{frame}\n")
        command.sent_frame = frame

    def _write(self, frame: str) -> float:
        data = frame.encode("ascii")
        deadline = time.monotonic() + self._reply_timeout
        if self._port.write(data) != len(data):
            raise OSError("partial serial write")
        return deadline

    def _expire(self, received: float) -> None:
        if self._sync_deadline is not None and received > self._sync_deadline:
            self._invalidate("sync_timeout", self._retry_interval)
        with self._lock:
            command = self._command
        if command is not None and command.deadline is not None and received > command.deadline:
            self._invalidate("reply_timeout")

    def _receive(self, reply: Reply, received_at: datetime, received: float) -> None:
        if reply.kind in ("MOTION", "DOORBELL"):
            self._visit_sequence += 1
            self.events.put(LinkEvent(
                reply.kind, None, received_at, reply.frame,
                received_monotonic=received, visit_sequence=self._visit_sequence,
            ))
            return
        if reply.kind == "BOOT":
            self._invalidate("uno_boot", reply=reply, received_at=received_at)
            return
        if reply.kind == "KEYPAD":
            with self._lock:
                if self._state is not None:
                    self._state = reply.state
                self.events.put(LinkEvent("KEYPAD", reply.state, received_at, reply.frame))
            return
        if reply.kind == "STATE" and reply.rid == self._sync_rid:
            with self._lock:
                self._state = reply.state
                self.events.put(LinkEvent("STATE", reply.state, received_at, reply.frame, reply.rid))
            self._sync_rid = self._sync_deadline = None
            return

        with self._lock:
            command = self._command
        if command is None or command.deadline is None or command.rid != reply.rid:
            _LOG.debug("Uno reply has no matching pending request: %s", reply.frame)
        elif reply.kind == "ERR":
            self._invalidate(reply.detail, reply=reply, received_at=received_at, status="rejected")
        elif reply.state != command.target:
            self._invalidate("wrong_target", reply=reply, received_at=received_at)
        else:
            with self._lock:
                self._state = reply.state
                self.events.put(LinkEvent("OK", reply.state, received_at, reply.frame, reply.rid, reply.detail))
            self._finish("success", reply=reply, received_at=received_at)

    def _finish(
        self, status: str, error: Optional[str] = None,
        reply: Optional[Reply] = None, received_at: Optional[datetime] = None,
    ) -> None:
        with self._lock:
            command, self._command = self._command, None
            state = self._state
        if command is not None:
            command.future.set_result(CommandResult(
                status=status, target=command.target, state=state, rid=command.rid,
                effect=reply.detail if status == "success" else None,
                error=error, sent_frame=command.sent_frame,
                received_frame=reply.frame if reply is not None else None,
                received_at=received_at,
            ))

    def _invalidate(
        self, reason: str, delay: float = 0.0, *, reply: Optional[Reply] = None,
        received_at: Optional[datetime] = None, status: str = "unknown",
    ) -> None:
        with self._lock:
            if self._state is not None:
                self.events.put(LinkEvent(
                    "UNKNOWN", None, received_at, reply.frame if reply else None,
                    reply.rid if reply else None, reason=reason,
                ))
            self._state = None
        self._sync_rid = self._sync_deadline = None
        self._retry_at = time.monotonic() + delay
        self._finish(status, reason, reply, received_at)

    def _close_port(self) -> None:
        port, self._port = self._port, None
        self._receiver.clear()
        if port is not None:
            try:
                port.close()
            except OSError as exc:
                _LOG.debug("Could not close Uno serial port: %s", exc)
