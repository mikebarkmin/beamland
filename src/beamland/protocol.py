"""Bytello/EasiAir message framing used by Clevershare.

Every message is a protobuf ``BytelloMessage``::

    message BytelloMessage { int32 version = 1; int32 commandType = 2;
                             int32 commandId = 3; int32 sequence = 4;
                             int64 timestamp = 5; string payload = 6; }

``payload`` is JSON. On TCP each message is prefixed with its length as a
varint32. On UDP a datagram holds one message without a prefix.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

PROTOCOL_VERSION = 76      # header version we send; receivers reject 1 with -104
UDP_BEAT_VERSION = 75      # the Windows client uses 0x4b for its UDP heartbeat


class Cmd:
    """(commandType, commandId) pairs. C2R = client→receiver, R2C = receiver→client."""
    HEARTBEAT = (0, 0)
    CONNECT_REQUEST = (1, 1)
    CONNECT_RESPONSE = (1, 101)
    DISCONNECT = (1, 102)              # the board removed this device
    WINDOW_COUNT = (1, 106)            # {numOfWindows}: casts shown on the board
    ACTIVE_STATE = (1, 109)            # {activated}: 0 = receiver licence not activated
    LOCK_STATE = (1, 110)              # {windowsLocked}
    FULL_SCREEN = (1, 5)
    FULL_SCREEN_STATE = (1, 105)
    CAST_INVITE = (6, 101)             # the board asks this device to share its screen
    CAST_REQUEST = (6, 2)
    CAST_RESPONSE = (6, 102)
    CAST_STOP = (6, 3)
    CAST_STOPPED = (6, 103)            # {type}: 2 = another device took the screen
    WINDOW_DIRECTION = (6, 4)
    DESIRED_ENCODE = (6, 105)
    TOUCH_BACK = (6, 6)
    TOUCH_BACK_PORT = (6, 106)
    CTCP_PORT = (6, 12)
    KEY_FRAME_REQUEST = (6, 113)
    UDP_HEARTBEAT = (3, 81)


class Touch:
    """commandId of touch-back events (commandType 3), sent by the board over UDP.

    Coordinates ``x``/``y`` are 0..65535 over the cast image; for WHEEL they are
    scroll deltas.
    """
    LEFT_DOWN = 21
    LEFT_UP = 22
    RIGHT_DOWN = 23
    RIGHT_UP = 24
    MOVE = 25
    LEFT_CLICK = 26
    RIGHT_CLICK = 27
    DOUBLE_CLICK = 28
    WHEEL = 29
    CURSOR_MOVE = 61

    NAMES = {21: "LEFT_DOWN", 22: "LEFT_UP", 23: "RIGHT_DOWN", 24: "RIGHT_UP",
             25: "MOVE", 26: "LEFT_CLICK", 27: "RIGHT_CLICK", 28: "DOUBLE_CLICK",
             29: "WHEEL", 61: "CURSOR_MOVE"}


def varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_varint(buf: bytes, i: int = 0) -> tuple[int, int]:
    """Return (value, next index). Raises IndexError if buf is incomplete."""
    shift = n = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


@dataclass
class Message:
    command_type: int
    command_id: int
    payload: dict = field(default_factory=dict)
    sequence: int = 0
    version: int = PROTOCOL_VERSION
    timestamp: int = 0
    raw_payload: str = ""

    @property
    def cmd(self) -> tuple[int, int]:
        return self.command_type, self.command_id

    def encode(self, *, length_prefix: bool = True, payload_bytes: bytes | None = None) -> bytes:
        body = bytearray()
        ts = self.timestamp or int(time.time() * 1000)
        for num, val in ((1, self.version), (2, self.command_type), (3, self.command_id),
                         (4, self.sequence), (5, ts)):
            if val:
                body += varint(num << 3) + varint(val)
        p = payload_bytes if payload_bytes is not None else \
            json.dumps(self.payload, separators=(",", ":")).encode()
        if p:
            body += varint(6 << 3 | 2) + varint(len(p)) + p
        return (varint(len(body)) + bytes(body)) if length_prefix else bytes(body)

    @classmethod
    def decode(cls, body: bytes) -> "Message":
        vals = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        raw = ""
        i = 0
        while i < len(body):
            key, i = read_varint(body, i)
            num, wire = key >> 3, key & 7
            if wire == 0:
                v, i = read_varint(body, i)
                if num in vals:
                    vals[num] = v
            elif wire == 2:
                ln, i = read_varint(body, i)
                if num == 6:
                    raw = body[i:i + ln].decode("utf-8", "replace")
                i += ln
            elif wire == 1:
                i += 8
            elif wire == 5:
                i += 4
            else:
                raise ValueError(f"unsupported wire type {wire}")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {}
        return cls(vals[2], vals[3], payload if isinstance(payload, dict) else {},
                   vals[4], vals[1], vals[5], raw)


class StreamDecoder:
    """Splits a TCP byte stream into length-prefixed messages."""

    def __init__(self) -> None:
        self.buf = b""

    def feed(self, data: bytes) -> list[Message]:
        self.buf += data
        out = []
        while self.buf:
            try:
                ln, i = read_varint(self.buf)
            except IndexError:
                break
            if len(self.buf) < i + ln:
                break
            body, self.buf = self.buf[i:i + ln], self.buf[i + ln:]
            out.append(Message.decode(body))
        return out
