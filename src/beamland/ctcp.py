"""CTCP: the receiver's feedback channel for the video stream (RTCP-like).

From the Android sender (com.seewo.easiair.protocol.ctcp.CtcpPackage,
swstclient.module.network.{n,p,y}, codec.CtcpHandler):

* The sender opens TCP to ``ctcpPort`` from the ScreenShareResponse and announces
  its local port with control message 6/12 ``{"port": local_port}``.
* Packets are big-endian, bits counted from the MSB, the total length in byte 2::

      0  version:2 padding:1 fmt:5     1  payloadType (1 = SR, 2 = RR)
      2  length (23 SR / 39 RR)        3  int32 index
      7  int32 packageSize            11  int32 renderTp (sender ms since start)
     15  int64 senderOC (bytes sent)
     RR only: 23 int32 receiverTP, 27 int32 receiverPC, 31 int64 receiverOC

* ``index`` counts every video packet from 0 (SPS and PPS included) and
  ``senderOC`` sums their data bytes without the 12-byte header. The sender sends
  an SR at most every 200 ms, and only after the board answered the last one
  with an RR (payloadType 2, fmt 1). The official client feeds the RRs to a
  delay-based bandwidth estimator and drops frames when told to.

Here the RR is used more simply: ``receiverPC`` says how many packets the board
has taken in, so the age of the oldest packet it has not got yet is how far the
picture on the board lags behind the laptop.
"""
from __future__ import annotations

import collections
import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

SR, RR = 1, 2
_SR = struct.Struct(">BBBiiiq")          # 23 bytes
_RR = struct.Struct(">BBBiiiqiiq")       # 39 bytes
SR_INTERVAL = 0.2
RR_STALE = 0.6                           # seconds without an RR before lag is unknown


@dataclass
class Report:
    version: int
    fmt: int
    payload_type: int
    index: int
    package_size: int
    render_tp: int
    sender_oc: int
    receiver_tp: int = 0
    receiver_pc: int = 0
    receiver_oc: int = 0


def encode_sr(index: int, size: int, tp_ms: int, octets: int) -> bytes:
    return _SR.pack(1 << 6, SR, _SR.size, index, size, tp_ms & 0x7FFFFFFF, octets)


def decode(buf: bytes) -> Report:
    pt = buf[1]
    if pt == RR and len(buf) >= _RR.size:
        f = _RR.unpack_from(buf)
    elif len(buf) >= _SR.size:
        f = _SR.unpack_from(buf)
    else:
        raise ValueError(f"short CTCP packet ({len(buf)} bytes)")
    return Report(f[0] >> 6, f[0] & 31, pt, *f[3:])


class CtcpLink(threading.Thread):
    """Sends sender reports, reads receiver reports and tracks how far the board lags."""

    def __init__(self, ip: str, port: int) -> None:
        super().__init__(name="cs-ctcp", daemon=True)
        self.sock = socket.create_connection((ip, port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.05)
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._sent: collections.deque[tuple[int, float]] = collections.deque()  # (index, time)
        self._count = 0            # packets handed to the video socket
        self._octets = 0
        self._last_size = 0
        self._armed = True
        self._sr_time = 0.0
        self._rr_time: float | None = None
        self._lag: float | None = None
        self.reports = 0
        self.rtt: float | None = None
        self.disabled: str | None = None

    @property
    def local_port(self) -> int:
        return self.sock.getsockname()[1]

    # -- called from the video thread -----------------------------------
    def sent(self, index: int, size: int) -> None:
        with self._lock:
            self._sent.append((index, time.monotonic()))
            self._count = index + 1
            self._octets += size
            self._last_size = size

    def lag(self) -> float | None:
        """Seconds the board is behind (age of the oldest packet it lacks), or None if unknown."""
        with self._lock:
            if self.disabled or self._rr_time is None:
                return None
            now = time.monotonic()
            if now - self._rr_time > RR_STALE:
                # A missing report is not evidence that video stopped arriving.
                return None
            return self._lag

    # -- thread -----------------------------------------------------------
    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        buf = b""
        try:
            while not self.stop_event.is_set():
                self._maybe_send_sr()
                try:
                    data = self.sock.recv(4096)
                except socket.timeout:
                    continue
                if not data:
                    log.debug("ctcp: receiver closed the connection")
                    break
                buf += data
                while len(buf) >= 3:
                    n = buf[2]
                    if n < _SR.size:
                        raise ValueError(f"bad CTCP length {n}: {buf[:8].hex()}")
                    if len(buf) < n:
                        break
                    self._on_report(decode(buf[:n]))
                    buf = buf[n:]
        except (OSError, ValueError) as e:
            if not self.stop_event.is_set():
                log.warning("ctcp stopped: %s", e)
        finally:
            with self._lock:
                self.disabled = self.disabled or "closed"
            self.sock.close()

    def _maybe_send_sr(self) -> None:
        now = time.monotonic()
        with self._lock:
            # Re-arm after a while in case a report never comes.
            if not (self._armed or now - self._sr_time > 2) or now - self._sr_time < SR_INTERVAL:
                return
            pkt = encode_sr(max(self._count - 1, 0), self._last_size,
                            int((now - self._t0) * 1000), self._octets)
            self._armed = False
            self._sr_time = now
        self.sock.sendall(pkt)

    def _on_report(self, r: Report) -> None:
        now = time.monotonic()
        self.reports += 1
        if self.reports <= 5:
            log.debug("ctcp <<< %s", r)
        if r.payload_type != RR:
            return
        with self._lock:
            self._armed = True
            self.rtt = now - self._sr_time
            self._rr_time = now
            got = r.receiver_pc
            if got > self._count + 1:
                self.disabled = f"receiverPC {got} > packets sent {self._count}"
                log.warning("ctcp: %s; not using it to limit lag", self.disabled)
                return
            while self._sent and self._sent[0][0] < got:
                self._sent.popleft()
            self._lag = now - self._sent[0][1] if self._sent else 0.0
