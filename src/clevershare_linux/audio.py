"""System audio to the board's audioPort: AAC-LC, 44.1 kHz stereo.

From the Android sender (swstclient.module.network.a "AudioConnector",
codec.ScreenProjectionEncoder(false), libscreencamera.base.d):

* TCP to ``audioPort`` from the ScreenShareResponse, after asking for audio in
  the ScreenShareRequest: ``supportAudio: true`` and
  ``audio: {codec: 11, sampleRate: 44100, channel: 2, adtsEnabled}``.
* Each packet: ``int32 length | int32 timestamp | AAC frame`` (big-endian, no
  CTCP index). The field that carries the packet type on the video connection
  carries ``(int) SystemClock.elapsedRealtime()``, milliseconds, here.
* With ``adtsEnabled`` every frame starts with a 7-byte ADTS header.

Capture is the monitor of the default output (what the laptop plays), through
PipeWire's PulseAudio interface.
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time

log = logging.getLogger(__name__)

SAMPLE_RATE = 44100
CHANNELS = 2
AAC = 11

# Keep at most this much audio waiting in the socket; older audio is worth less
# than staying in step with the picture.
MAX_QUEUE_SECONDS = 0.3


def request_params() -> dict:
    return {"codec": AAC, "sampleRate": SAMPLE_RATE, "channel": CHANNELS, "adtsEnabled": True}


def _queued_bytes(sock: socket.socket) -> int:
    from .video import _queued_bytes as q
    return q(sock)


class AudioStreamer(threading.Thread):
    def __init__(self, ip: str, port: int, *, kbps: int = 128,
                 device: str = "@DEFAULT_MONITOR@") -> None:
        super().__init__(name="cs-audio", daemon=True)
        import gi
        gi.require_version("Gst", "1.0")
        gi.require_version("GstApp", "1.0")
        from gi.repository import Gst, GstApp  # noqa: F401 (GstApp: appsink methods)
        Gst.init(None)
        self.Gst = Gst
        self.ip, self.port = ip, port
        self.kbps, self.device = kbps, device
        self.stop_event = threading.Event()
        self.frames = 0
        self.dropped = 0
        self.error: str | None = None
        self.sock: socket.socket | None = None
        self.pipeline = None

    def _describe(self) -> str:
        Gst = self.Gst
        if Gst.ElementFactory.find("fdkaacenc"):
            enc = f"fdkaacenc bitrate={self.kbps * 1000}"
        elif Gst.ElementFactory.find("avenc_aac"):
            enc = f"avenc_aac bitrate={self.kbps * 1000}"
        else:
            raise RuntimeError("no AAC encoder in GStreamer (fdkaacenc or avenc_aac)")
        return (f"pulsesrc device={self.device} buffer-time=40000 latency-time=10000 "
                f"do-timestamp=true ! audioconvert ! audioresample ! "
                f"audio/x-raw,rate={SAMPLE_RATE},channels={CHANNELS} ! {enc} ! aacparse ! "
                f"audio/mpeg,mpegversion=4,stream-format=adts ! "
                f"appsink name=sink sync=false max-buffers=50 drop=true")

    def stop(self) -> None:
        self.stop_event.set()
        sock = self.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def run(self) -> None:
        Gst = self.Gst
        try:
            with socket.create_connection((self.ip, self.port), timeout=10) as sock:
                self.sock = sock
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.pipeline = Gst.parse_launch(self._describe())
                sink = self.pipeline.get_by_name("sink")
                self.pipeline.set_state(Gst.State.PLAYING)
                max_queue = int(self.kbps * 1000 / 8 * MAX_QUEUE_SECONDS) + 1024
                while not self.stop_event.is_set():
                    sample = sink.try_pull_sample(500 * Gst.MSECOND)
                    if sample is None:
                        msg = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
                        if msg:
                            raise RuntimeError(f"GStreamer: {msg.parse_error()[0].message}")
                        continue
                    buf = sample.get_buffer()
                    data = buf.extract_dup(0, buf.get_size())
                    if _queued_bytes(sock) > max_queue:
                        self.dropped += 1
                        continue
                    ts = int(time.monotonic() * 1000) & 0x7FFFFFFF
                    sock.sendall(struct.pack(">ii", len(data), ts) + data)
                    self.frames += 1
        except (OSError, RuntimeError) as e:
            if not self.stop_event.is_set():
                self.error = f"audio stream: {e}"
                log.warning("%s", self.error)
        finally:
            if self.pipeline is not None:
                self.pipeline.set_state(Gst.State.NULL)
            self.sock = None
