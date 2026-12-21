"""Touch-back receiver: UDP heartbeats to the board, touch events back.

After ``6/6 {toggle:1}`` the board answers with ``udpServerPort``. The client
sends heartbeats (3/81) from a local UDP socket to that port; the board then
sends touch events (commandType 3, see protocol.Touch) to the heartbeat's
source address. Which heartbeat variant the receiver needs is not pinned down
yet, so all known variants are sent (raw and length-prefixed).
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
from typing import Callable

from .protocol import PROTOCOL_VERSION, UDP_BEAT_VERSION, Cmd, Message

log = logging.getLogger(__name__)


class TouchBackReceiver(threading.Thread):
    def __init__(self, ip: str, port: int, on_event: Callable[[Message], None],
                 on_idle: Callable[[], None] | None = None) -> None:
        super().__init__(name="cs-touch", daemon=True)
        self.ip, self.port, self.on_event = ip, port, on_event
        self.on_idle = on_idle
        self.stop_event = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))
        self.sock.settimeout(0.25)
        self.events = 0
        self._seq = 0

    @property
    def local_port(self) -> int:
        return self.sock.getsockname()[1]

    def stop(self) -> None:
        self.stop_event.set()

    def _beat(self) -> None:
        self._seq += 1
        payloads = (b"", b"{}", json.dumps({"timestamp": int(time.time() * 1000),
                                            "mPort": self.local_port}).encode())
        for version in (UDP_BEAT_VERSION, PROTOCOL_VERSION):
            for p in payloads:
                msg = Message(*Cmd.UDP_HEARTBEAT, sequence=self._seq, version=version)
                for prefix in (False, True):
                    try:
                        self.sock.sendto(msg.encode(length_prefix=prefix, payload_bytes=p),
                                         (self.ip, self.port))
                    except OSError as e:
                        log.debug("heartbeat send failed: %s", e)

    def run(self) -> None:
        last = 0.0
        last_input = None
        log.debug("touch-back: local UDP %d -> %s:%d", self.local_port, self.ip, self.port)
        while not self.stop_event.is_set():
            if time.monotonic() - last >= 1.0:
                self._beat()
                last = time.monotonic()
            try:
                data, src = self.sock.recvfrom(65536)
                if src[0] != self.ip:
                    continue
            except socket.timeout:
                if self.on_idle and last_input is not None and time.monotonic() - last_input > 0.5:
                    last_input = None
                    try:
                        self.on_idle()
                    except Exception:
                        log.exception("touch idle handler failed")
                continue
            except OSError:
                break
            try:
                msg = Message.decode(data)
            except Exception:
                log.debug("undecodable UDP packet: %s", data[:64].hex())
                continue
            if msg.command_type != 3:
                continue
            last_input = time.monotonic()
            self.events += 1
            try:
                self.on_event(msg)
            except Exception:
                log.exception("touch handler failed")
        self.sock.close()
