"""Frame sources: capture + H.264 encoding, yielding ``(params, frame, key)``.

``params`` are the SPS/PPS NAL units (without start codes), ``frame`` is one
access unit in Annex-B without SPS/PPS, ``key`` says whether it is an IDR.

* :class:`GstEncoder` encodes in-process with GStreamer. It can make a key
  frame on request (the board's 6/113), change the bitrate while running
  (driven by CTCP lag) and limit the frame rate (the board's 6/105). Its input
  is the screen cast portal (PipeWire), raw frames from wf-recorder for a
  named monitor, or a test image.
* :class:`FlvSource` is the old path without PyGObject: wf-recorder (or
  ffmpeg for the test image) encodes and we read its FLV output.
"""
from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
import threading
import time
from typing import Callable, Iterator

from .video import START, iter_frames, test_pattern_cmd, wf_recorder_cmd

log = logging.getLogger(__name__)

Frame = tuple[tuple[bytes, ...], bytes, bool]


def gst_available() -> bool:
    try:
        import gi
        gi.require_version("Gst", "1.0")
        gi.require_version("GstVideo", "1.0")
        gi.require_version("GstApp", "1.0")
        from gi.repository import Gst, GstApp, GstVideo  # noqa: F401
    except (ImportError, ValueError):
        return False
    return True


def probe_size(stream) -> tuple[int, int]:
    """Read negotiated pixel dimensions when the portal omits logical size."""
    from gi.repository import Gst
    Gst.init(None)
    pipe = Gst.parse_launch(f"pipewiresrc fd={stream.fd} path={stream.node_id} "
                            "! appsink name=probe sync=false max-buffers=1")
    try:
        pipe.set_state(Gst.State.PLAYING)
        sample = pipe.get_by_name("probe").try_pull_sample(5 * Gst.SECOND)
        if sample is None:
            raise RuntimeError("could not determine the selected PipeWire stream size")
        caps = sample.get_caps().get_structure(0)
        return caps.get_value("width"), caps.get_value("height")
    finally:
        pipe.set_state(Gst.State.NULL)


def va_available() -> bool:
    """VA-API H.264 encoding in GStreamer (vah264enc + vapostproc)."""
    if not gst_available():
        return False
    from gi.repository import Gst
    Gst.init(None)
    return all(Gst.ElementFactory.find(e) for e in ("vah264enc", "vapostproc"))


def split_annexb(data: bytes) -> list[bytes]:
    """Split an Annex-B byte stream into NAL units (start codes removed)."""
    nals = []
    i = data.find(b"\x00\x00\x01")
    while i >= 0:
        start = i + 3
        nxt = data.find(b"\x00\x00\x01", start)
        end = len(data) if nxt < 0 else nxt
        nal = data[start:end]
        if nxt >= 0 and nal.endswith(b"\x00"):   # 4-byte start code of the next NAL
            nal = nal[:-1]
        if nal:
            nals.append(nal)
        i = nxt
    return nals


class FrameSource:
    """Interface of a frame source; the controls are optional."""
    can_control = False
    skip_frame: Callable[[], bool] | None = None

    def frames(self) -> Iterator[Frame]:
        raise NotImplementedError

    def request_key_frame(self) -> None:
        pass

    def set_bitrate(self, kbps: int) -> None:
        pass

    def set_max_fps(self, fps: int) -> None:
        pass

    def stop(self) -> None:
        pass


class FlvSource(FrameSource):
    """External encoder writing FLV to a pipe (wf-recorder or ffmpeg)."""

    def __init__(self, cmd: list[str], verbose: bool = False) -> None:
        self.cmd = cmd
        self.verbose = verbose
        self.error: str | None = None
        self._proc: subprocess.Popen | None = None
        self._stopped = False

    @classmethod
    def screen(cls, output: str, fps: int, encoder: str, kbps: int, verbose: bool) -> "FlvSource":
        return cls(wf_recorder_cmd(output, fps, encoder, kbps), verbose)

    @classmethod
    def test_pattern(cls, width: int, height: int, fps: int, kbps: int,
                     verbose: bool) -> "FlvSource":
        return cls(test_pattern_cmd(width, height, fps, kbps), verbose)

    def frames(self) -> Iterator[Frame]:
        # May run again after stop(): a new encoder process for a new connection.
        self._stopped = False
        log.debug("encoder: %s", " ".join(self.cmd))
        self._proc = subprocess.Popen(
            self.cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
            stderr=None if self.verbose else subprocess.DEVNULL)
        assert self._proc.stdout is not None
        try:
            yield from iter_frames(self._proc.stdout)
        finally:
            self._finish()

    def _finish(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.stdout:
            proc.stdout.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.returncode not in (0, -15) and not self._stopped:
            raise RuntimeError(f"encoder exited with {proc.returncode} "
                               "(use -vv for encoder output)")

    def stop(self) -> None:
        self._stopped = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


class GstEncoder(FrameSource):
    """GStreamer pipeline: <input> → scale/convert → H.264 → appsink."""
    can_control = True

    def __init__(self, input_desc: str, width: int, height: int, *, fps: int, kbps: int,
                 encoder: str = "x264", proc_cmd: list[str] | None = None,
                 verbose: bool = False) -> None:
        import gi
        gi.require_version("Gst", "1.0")
        gi.require_version("GstVideo", "1.0")
        gi.require_version("GstApp", "1.0")
        from gi.repository import Gst, GstApp, GstVideo  # noqa: F401 (GstApp: appsink methods)
        Gst.init(None)
        self.Gst, self.GstVideo = Gst, GstVideo
        self.width, self.height = width & ~1, height & ~1
        self.fps = fps
        self.kbps = kbps
        self.encoder = encoder
        self.verbose = verbose
        self._input_desc = input_desc
        self._proc_cmd = proc_cmd
        self._proc: subprocess.Popen | None = None
        self.portal_session = None        # ScreenCast to close when done (set by the caller)
        self._stop = threading.Event()
        self._min_interval = 0            # ns between frames given to the encoder
        self.set_max_fps(fps)             # the portal delivers up to the refresh rate
        self._next_pts: int | None = None
        self._key_requested = 0.0
        self.pipeline = None
        self.enc = None

    # -- construction -----------------------------------------------------
    @classmethod
    def portal(cls, stream, width: int, height: int, **kw) -> "GstEncoder":
        # keepalive-time resends the last picture, so a still screen keeps
        # producing frames (needed to answer key frame requests).
        # ``path`` (deprecated, but the only property that takes the portal's
        # node id; ``target-object`` wants a name or serial and silently falls
        # back to the default source, e.g. a webcam). The size is left to
        # negotiation: PipeWire offers the native size, scaled after.
        src = (f"pipewiresrc fd={stream.fd} path={stream.node_id} "
               f"keepalive-time=250 do-timestamp=true")
        return cls(src, width, height, **kw)

    @classmethod
    def wf_recorder(cls, output: str, width: int, height: int, *, fps: int, **kw) -> "GstEncoder":
        if not shutil.which("wf-recorder"):
            raise RuntimeError("wf-recorder not found (needed to capture a named monitor)")
        width, height = width & ~1, height & ~1
        # -r adds a constant-rate filter that holds a frame. For small
        # outputs let the leaky queue pick the latest capture instead.
        rate = ["-r", str(fps)] if width * height > 1920 * 1200 else []
        cmd = ["wf-recorder", "-y", "-D", "-o", output, *rate, "-b", "0",
               "-c", "rawvideo", "-m", "rawvideo", "-x", "yuv420p", "-f", "pipe:1"]
        src = (f"fdsrc name=fdsrc ! rawvideoparse width={width} height={height} "
               f"format=i420 framerate={fps}/1")
        return cls(src, width, height, fps=fps, proc_cmd=cmd, **kw)

    @classmethod
    def test_pattern(cls, width: int, height: int, **kw) -> "GstEncoder":
        # Drawing the ball at 4K can saturate a core before encoding starts.
        pattern = "smpte75 horizontal-speed=6" if width * height > 1920 * 1200 else "ball"
        src = (f"videotestsrc is-live=true pattern={pattern} ! "
               f"video/x-raw,width={width & ~1},height={height & ~1} ! "
               f"timeoverlay font-desc=\"Sans 48\"")
        return cls(src, width, height, **kw)

    def _describe(self) -> str:
        w, h, gop = self.width, self.height, self.fps * 4
        if self.encoder == "vaapi":
            convert = f"vapostproc ! video/x-raw(memory:VAMemory),format=NV12,width={w},height={h}"
            enc = (f"vah264enc name=enc bitrate={self.kbps} rate-control=cbr b-frames=0 "
                   f"key-int-max={gop} ref-frames=1 cpb-size={max(self.kbps // 4, 200)}")
        else:
            if self._proc_cmd:
                convert = "identity"  # rawvideoparse already supplies I420
            elif va_available():
                # Scale/convert on the GPU (also accepts GPU buffers from PipeWire);
                # x264 gets NV12 in system memory.
                convert = f"vapostproc ! video/x-raw,format=NV12,width={w},height={h}"
            else:
                convert = (f"videoconvert ! videoscale ! "
                           f"video/x-raw,format=I420,width={w},height={h}")
            enc = (f"x264enc name=enc tune=zerolatency speed-preset=ultrafast "
                   f"bitrate={self.kbps} vbv-buf-capacity=250 key-int-max={gop} "
                   f"bframes=0 ! video/x-h264,profile=constrained-baseline")
        # A one-frame leaky queue keeps the encoder from falling behind the screen.
        return (f"{self._input_desc} ! queue name=latest leaky=downstream max-size-buffers=1 "
                f"max-size-bytes=0 max-size-time=0 ! {convert} ! {enc} ! "
                f"h264parse config-interval=-1 ! "
                f"video/x-h264,stream-format=byte-stream,alignment=au ! "
                f"appsink name=sink sync=false max-buffers=1 drop=false")

    def _start(self) -> None:
        Gst = self.Gst
        desc = self._describe()
        log.debug("pipeline: %s", desc)
        self.pipeline = Gst.parse_launch(desc)
        self.enc = self.pipeline.get_by_name("enc")
        self.sink = self.pipeline.get_by_name("sink")
        if self._proc_cmd:
            log.debug("capture: %s", shlex.join(self._proc_cmd))
            self._proc = subprocess.Popen(
                self._proc_cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                stderr=None if self.verbose else subprocess.DEVNULL)
            self.pipeline.get_by_name("fdsrc").set_property("fd", self._proc.stdout.fileno())
        self.pipeline.get_by_name("latest").get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER, self._limit_rate)
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError(self._bus_error() or "could not start the GStreamer pipeline")

    # -- controls ----------------------------------------------------------
    def _limit_rate(self, _pad, info):
        """Drop frames before the encoder to honour set_max_fps()."""
        # Raw pipes have synthetic PTS, unrelated to actual monitor refresh.
        pts = time.monotonic_ns() if self._proc_cmd else info.get_buffer().pts
        if pts != self.Gst.CLOCK_TIME_NONE and not self._due(pts):
            return self.Gst.PadProbeReturn.DROP
        if self.skip_frame and self.skip_frame():
            return self.Gst.PadProbeReturn.DROP
        return self.Gst.PadProbeReturn.OK

    def _due(self, pts: int) -> bool:
        # Keep fractional progress across ticks (e.g. 26 fps from a 30 Hz
        # source). Restart after idle or a backwards timestamp jump.
        interval = self._min_interval
        deadline = self._next_pts
        if deadline is None or abs(pts - deadline) > interval:
            deadline = pts
        if pts + interval // 20 < deadline:
            return False
        self._next_pts = deadline + interval
        return True

    def request_key_frame(self) -> None:
        now = time.monotonic()
        if self.enc is None or now - self._key_requested < 0.2:
            return
        self._key_requested = now
        ev = self.GstVideo.video_event_new_upstream_force_key_unit(
            self.Gst.CLOCK_TIME_NONE, True, 0)
        self.enc.get_static_pad("src").send_event(ev)

    def set_bitrate(self, kbps: int) -> None:
        if self.enc is not None and kbps != self.kbps:
            self.kbps = kbps
            self.enc.set_property("bitrate", kbps)
            if self.encoder == "vaapi":
                self.enc.set_property("cpb-size", max(kbps // 4, 200))

    def set_max_fps(self, fps: int) -> None:
        fps = max(1, min(fps, self.fps))
        self._min_interval = 1_000_000_000 // fps
        self._next_pts = None

    # -- output ------------------------------------------------------------
    def _bus_error(self) -> str | None:
        bus = self.pipeline.get_bus()
        msg = bus.pop_filtered(self.Gst.MessageType.ERROR | self.Gst.MessageType.EOS)
        if msg is None:
            return None
        if msg.type == self.Gst.MessageType.EOS:
            return "capture ended"
        err, dbg = msg.parse_error()
        log.debug("GStreamer: %s", dbg)
        return f"GStreamer: {err.message}"

    def frames(self) -> Iterator[Frame]:
        # May run again after stop() (a new connection to the board): a new
        # pipeline on the same capture; the portal's PipeWire fd stays open.
        self._stop.clear()
        self._next_pts = None
        self._start()
        params: dict[int, bytes] = {}
        try:
            while not self._stop.is_set():
                sample = self.sink.try_pull_sample(500 * self.Gst.MSECOND)
                if sample is None:
                    err = self._bus_error()
                    if err and not self._stop.is_set():
                        raise RuntimeError(err)
                    if self._proc and self._proc.poll() is not None and not self._stop.is_set():
                        raise RuntimeError(f"wf-recorder exited with {self._proc.returncode} "
                                           "(use -vv for its output)")
                    continue
                buf = sample.get_buffer()
                ok, info = buf.map(self.Gst.MapFlags.READ)
                if not ok:
                    continue
                try:
                    data = bytes(info.data)
                finally:
                    buf.unmap(info)
                picture = []
                for nal in split_annexb(data):
                    t = nal[0] & 31
                    if t in (7, 8):
                        params[t] = nal
                    elif t != 9:                 # drop access unit delimiters
                        picture.append(nal)
                types = {nal[0] & 31 for nal in picture}
                if not types.intersection((1, 5)) or 7 not in params or 8 not in params:
                    continue
                yield (params[7], params[8]), START + START.join(picture), 5 in types
        finally:
            self._shutdown()

    def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def _shutdown(self) -> None:
        if self.pipeline is not None:
            self.pipeline.set_state(self.Gst.State.NULL)
        if self._proc:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()
            if self._proc.stdout:
                self._proc.stdout.close()
