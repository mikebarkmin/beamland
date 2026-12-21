"""Send Annex-B H.264 frames to the receiver's videoPort.

Each packet holds a big-endian length, an index (for CTCP), type 0, and H.264
data. SPS and PPS go in separate packets, followed by one packet per frame.
"""
from __future__ import annotations

import fcntl
import logging
import shutil
import socket
import struct
import threading
import time
from typing import IO, TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from .capture import FrameSource
    from .ctcp import CtcpLink

log = logging.getLogger(__name__)

START = b"\x00\x00\x00\x01"


def _read_exact(stream: IO[bytes], size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated encoder output")
    return data


def _avc_nals(data: bytes, length_size: int, count: int | None = None) -> Iterator[bytes]:
    while data and count != 0:
        size = int.from_bytes(data[:length_size], "big")
        end = length_size + size
        if not size or end > len(data):
            raise ValueError("invalid H.264 NAL length")
        yield data[length_size:end]
        data = data[end:]
        if count is not None:
            count -= 1
    if count:
        raise ValueError("missing H.264 parameter set")


def _avc_config(data: bytes) -> tuple[int, tuple[bytes, ...]]:
    if len(data) < 7 or data[0] != 1:
        raise ValueError("invalid H.264 decoder configuration")
    length_size = (data[4] & 3) + 1
    sps = tuple(_avc_nals(data[6:], 2, data[5] & 31))
    pps_offset = 6 + sum(2 + len(nal) for nal in sps)
    if not sps or pps_offset >= len(data) or not data[pps_offset]:
        raise ValueError("missing H.264 parameter sets")
    pps = tuple(_avc_nals(data[pps_offset + 1:], 2, data[pps_offset]))
    return length_size, sps + pps


def iter_frames(stream: IO[bytes]) -> Iterator[tuple[tuple[bytes, ...], bytes, bool]]:
    """Read each AVC frame from the local FLV pipe using its explicit tag length."""
    header = _read_exact(stream, 9)
    offset = int.from_bytes(header[5:], "big")
    if header[:3] != b"FLV" or offset < len(header):
        raise ValueError("expected FLV from the encoder")
    _read_exact(stream, offset - len(header) + 4)
    length_size = 0
    params: tuple[bytes, ...] = ()
    while first := stream.read(1):
        header = _read_exact(stream, 10)
        data = _read_exact(stream, int.from_bytes(header[:3], "big"))
        _read_exact(stream, 4)  # previous tag size
        if first != b"\x09":
            continue
        if len(data) < 5 or data[0] & 15 != 7:
            raise ValueError("expected H.264 video in the encoder output")
        if data[1] == 0:
            length_size, params = _avc_config(data[5:])
        elif data[1] == 1:
            if not length_size:
                raise ValueError("H.264 frame arrived before decoder configuration")
            nals = tuple(_avc_nals(data[5:], length_size))
            in_band = tuple(nal for nal in nals if (nal[0] & 31) in (7, 8))
            if in_band:
                updated_types = {nal[0] & 31 for nal in in_band}
                unchanged = tuple(nal for nal in params if (nal[0] & 31) not in updated_types)
                params = tuple(sorted(unchanged + in_band, key=lambda nal: nal[0] & 31))
            picture = tuple(nal for nal in nals if (nal[0] & 31) not in (7, 8))
            types = {nal[0] & 31 for nal in picture}
            if types.intersection((1, 5)):
                key = 5 in types
                yield params, START + START.join(picture), key


def x264_params(fps: int, kbps: int) -> list[str]:
    # Keep one encoder frame in flight and use a small VBV to limit bursts.
    return ["preset=ultrafast", "tune=zerolatency", "profile=baseline", f"g={fps}",
            "x264-params=sliced-threads=0:threads=1:"
            f"vbv-maxrate={kbps}:vbv-bufsize={max(kbps // 4, 200)}"]


def wf_recorder_cmd(output: str, fps: int, encoder: str = "x264", kbps: int = 5000) -> list[str]:
    if not shutil.which("wf-recorder"):
        raise RuntimeError("wf-recorder not found (needed for screen capture on wlroots/Hyprland)")
    # Continuous capture keeps frames and periodic IDRs arriving on static screens.
    cmd = ["wf-recorder", "-y", "-D", "-o", output, "-r", str(fps), "-m", "flv",
           "-f", "pipe:1", "-b", "0"]
    if encoder == "vaapi":
        cmd += ["-c", "h264_vaapi", "-d", "/dev/dri/renderD128",
                "-F", "scale_vaapi=format=nv12", "-p", f"g={fps}",
                "-p", "bf=0", "-p", "async_depth=1", "-p", "idr_interval=0",
                "-p", f"b={kbps}k", "-p", f"maxrate={kbps}k", "-p", "rc_mode=CBR"]
    else:
        cmd += ["--no-dmabuf", "-c", "libx264", "-x", "yuv420p"]
        for p in x264_params(fps, kbps):
            cmd += ["-p", p]
    return cmd


def test_pattern_cmd(width: int, height: int, fps: int, kbps: int = 5000) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re",
           "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "0"]
    for param in x264_params(fps, kbps):
        key, value = param.split("=", 1)
        cmd += [f"-{key}", value]
    return cmd + ["-flvflags", "no_duration_filesize", "-flush_packets", "1",
                  "-f", "flv", "pipe:1"]


# Linux TIOCOUTQ includes bytes already sent but awaiting an ACK. Only
# unsent bytes are waiting for transmission in the local TCP queue.
SIOCOUTQNSD = 0x894B


def _queued_bytes(sock: socket.socket) -> int:
    return struct.unpack("i", fcntl.ioctl(sock, SIOCOUTQNSD, bytes(4)))[0]


class VideoStreamer(threading.Thread):
    """Sends frames from a FrameSource to the board's videoPort.

    GStreamer sheds raw frames before encoding and adjusts bitrate under
    sustained pressure. External encoders must resume on an IDR after a drop.
    """

    def __init__(self, ip: str, port: int, source: "FrameSource", *, ctcp: bool = True,
                 kbps: int = 5000, max_lag: float = 0.16) -> None:
        super().__init__(name="cs-video", daemon=True)
        self.ip, self.port, self.source, self.ctcp = ip, port, source, ctcp
        self.stop_event = threading.Event()
        self.frames = 0
        self.dropped = 0
        self.error: str | None = None
        self.network_error = False        # the error was the connection, not the capture
        self.sock: socket.socket | None = None
        # Board-side lag from CTCP receiver reports (set once the link is up).
        self.link: CtcpLink | None = None
        self.max_lag = max_lag
        self.lag_drops = 0
        self.max_kbps = kbps
        self.min_kbps = max(300, kbps // 8)
        self.kbps = kbps
        self._rate_changed = 0.0
        self._last_congestion = 0.0
        self._waiting_for_key = False
        self._behind_since: float | None = None
        self._blocked_since: float | None = None

    def backlog(self) -> int:
        sock = self.sock
        try:
            return _queued_bytes(sock) if sock else 0
        except OSError:
            return 0

    def request_key_frame(self) -> None:
        self.source.request_key_frame()

    def set_max_fps(self, fps: int) -> None:
        self.source.set_max_fps(fps)

    def stop(self) -> None:
        self.stop_event.set()
        self.source.stop()
        sock = self.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def run(self) -> None:
        try:
            with socket.create_connection((self.ip, self.port), timeout=10) as sock:
                self.sock = sock
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if not self.stop_event.is_set():
                    if self.source.can_control:
                        self.source.skip_frame = self._skip_frame
                    try:
                        self._send_frames(sock)
                    finally:
                        if self.source.can_control:
                            self.source.skip_frame = None
        except (OSError, ValueError, RuntimeError) as e:
            if not self.stop_event.is_set():
                self.error = self.error or f"video stream: {e}"
                self.network_error = isinstance(e, OSError)
        finally:
            self.sock = None

    def _adapt_bitrate(self, congested: bool) -> None:
        """Multiplicative decrease on congestion, slow increase after 5 calm seconds."""
        if not self.source.can_control:
            return
        now = time.monotonic()
        if congested:
            self._last_congestion = now
            if now - self._rate_changed >= 1 and self.kbps > self.min_kbps:
                self._set_kbps(max(self.min_kbps, int(self.kbps * 0.7)), now)
        elif (self.kbps < self.max_kbps and now - self._last_congestion >= 5
              and now - self._rate_changed >= 2):
            self._set_kbps(min(self.max_kbps, int(self.kbps * 1.15) + 50), now)

    def _set_kbps(self, kbps: int, now: float) -> None:
        log.debug("bitrate %d -> %d kbit/s", self.kbps, kbps)
        self.kbps = kbps
        self._rate_changed = now
        self.source.set_bitrate(kbps)

    def _skip_frame(self, key: bool | None = None) -> bool:
        """Called before conversion for raw frames, after encoding for FLV."""
        link = self.link
        lag = link.lag() if link else None
        now = time.monotonic()
        # A long TCP stall can end just as the first delayed report arrives.
        # Time receiver pressure separately, and resume using reports as soon
        # as they catch up instead of disabling feedback for the whole cast.
        if lag is None or lag <= self.max_lag:
            self._behind_since = None
        elif self._behind_since is None:
            self._behind_since = now
        behind = self._behind_since is not None and now - self._behind_since < 1
        limit = max(16 * 1024, self.kbps * 100 // 8)
        if not behind and self.backlog() <= limit:
            self._blocked_since = None
            self._adapt_bitrate(False)
            if not self._waiting_for_key or key:
                self._waiting_for_key = False
                return False
            self.dropped += 1
            return True

        self._waiting_for_key = key is not None
        if self._blocked_since is None:
            self._blocked_since = now
        elapsed = now - self._blocked_since
        # A single large IDR or delayed ACK shouldn't permanently cut quality.
        if elapsed >= 0.13:
            self._adapt_bitrate(True)
        self.dropped += 1
        self.lag_drops += behind
        return True

    def _send_frames(self, sock: socket.socket) -> None:
        index = 0

        def packet(data: bytes) -> bytes:
            nonlocal index
            if self.ctcp:
                hdr = struct.pack(">iii", len(data), index, 0)
            else:
                hdr = struct.pack(">ii", len(data), 0)
            if self.link:
                self.link.sent(index, len(data))
            index += 1
            return hdr + data

        for params, frame, key in self.source.frames():
            if self.stop_event.is_set():
                break
            if not self.source.can_control and self._skip_frame(key):
                continue
            headers = b"".join(packet(START + nal) for nal in params) if key else b""
            sock.sendall(headers + packet(frame))
            self.frames += 1
