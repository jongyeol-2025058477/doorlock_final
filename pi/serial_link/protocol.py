"""Wire frames defined in the Pi–Uno communication contract."""

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterator, Optional


class State(str, Enum):
    LOCKED = "LOCKED"
    UNLOCKED = "UNLOCKED"


@dataclass(frozen=True)
class Reply:
    kind: str
    frame: str
    rid: Optional[str] = None
    state: Optional[State] = None
    detail: Optional[str] = None


_REPLY = re.compile(
    rb"(STATE|OK|ERR) ([0-9A-F]{16}:[0-9A-F]{8}) "
    rb"(LOCKED|UNLOCKED|ID_CONFLICT|STALE|UNSYNC)(?: (CHANGED|UNCHANGED))?"
)


def _parse(line: bytes) -> Optional[Reply]:
    if line == b"BOOT":
        return Reply("BOOT", "BOOT")
    if line in (b"EVENT MOTION", b"EVENT DOORBELL"):
        frame = line.decode("ascii")
        return Reply(frame.removeprefix("EVENT "), frame)
    if line == b"EVENT KEYPAD UNLOCKED":
        return Reply("KEYPAD", line.decode("ascii"), state=State.UNLOCKED)

    match = _REPLY.fullmatch(line)
    if match is None:
        return None
    kind, rid, value, effect = (
        part.decode("ascii") if part is not None else None for part in match.groups()
    )
    is_get = rid.endswith(":00000000")
    frame = line.decode("ascii")
    if kind == "ERR" and not is_get and value in {"ID_CONFLICT", "STALE", "UNSYNC"}:
        if effect is None:
            return Reply(kind, frame, rid, detail=value)
    if value in {"LOCKED", "UNLOCKED"}:
        if (kind == "STATE" and is_get and effect is None) or (
            kind == "OK" and not is_get and effect is not None
        ):
            return Reply(kind, frame, rid, State(value), effect)
    return None


class LineReceiver:
    """Assemble bounded LF-terminated frames across serial reads."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self._line = bytearray()
        self._discarding = False

    def feed(self, data: bytes) -> Iterator[Reply]:
        for byte in data:
            if byte == 0x0A:
                line = bytes(self._line)
                discarded = self._discarding
                self.clear()
                if not discarded:
                    reply = _parse(line.removesuffix(b"\r"))
                    if reply is not None:
                        yield reply
            elif not self._discarding:
                if len(self._line) == 64:
                    self._line.clear()
                    self._discarding = True
                else:
                    self._line.append(byte)
