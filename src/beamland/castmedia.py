"""Shared Wayland video and optional system audio for Cast and Wi-Fi Display."""
from contextlib import contextmanager

from . import capture
from .portal import ScreenCast


@contextmanager
def source(args, done):
    if not capture.gst_available():
        raise RuntimeError("Network displays require PyGObject and GStreamer")
    if args.test_pattern:
        yield "videotestsrc is-live=true pattern=ball"
        return
    sc = ScreenCast(remember=False)
    sc.cancel_event = done
    try:
        stream = sc.open()
        yield f"pipewiresrc fd={stream.fd} path={stream.node_id} keepalive-time=100 do-timestamp=true"
    finally:
        sc.close()


class Pipeline:
    def __init__(self, args, src, mode, output, audio):
        import gi
        gi.require_version("Gst", "1.0")
        gi.require_version("GstVideo", "1.0")
        from gi.repository import Gst, GstVideo
        Gst.init(None)
        self.Gst, self.GstVideo = Gst, GstVideo
        self.frames = 0
        self.kbps = args.bitrate or 5000
        width, height, fps = mode
        if args.encoder == "vaapi":
            enc = (f"vah264enc name=enc bitrate={self.kbps} key-int-max={fps} "
                   "b-frames=0 rate-control=cbr")
        else:
            enc = (f"x264enc name=enc tune=zerolatency speed-preset=ultrafast "
                   f"bitrate={self.kbps} key-int-max={fps} bframes=0 vbv-buf-capacity=250")
        hls = output.startswith("hlssink2")
        video_pad = "out.video" if hls else "out.sink_4113"
        audio_pad = "out.audio" if hls else "out.sink_4352"
        desc = (f"{output} {src} ! queue leaky=downstream max-size-buffers=2 ! "
                "videoconvert ! videoscale add-borders=true ! videorate ! "
                f"video/x-raw,format=NV12,width={width},height={height},"
                f"pixel-aspect-ratio=1/1,framerate={fps}/1 ! {enc} ! "
                "video/x-h264,profile=constrained-baseline ! h264parse config-interval=-1 ! "
                f"video/x-h264,stream-format=byte-stream,alignment=au ! queue ! {video_pad}")
        if audio:
            encoder = "fdkaacenc" if Gst.ElementFactory.find("fdkaacenc") else "avenc_aac"
            sound = ("audiotestsrc is-live=true volume=0.02" if args.test_pattern else
                     "pulsesrc device=@DEFAULT_MONITOR@ do-timestamp=true")
            desc += (f" {sound} ! audioconvert ! audioresample ! audio/x-raw,channels=2,rate=48000 "
                     f"! {encoder} bitrate={args.audio_bitrate * 1000} ! aacparse ! "
                     f"audio/mpeg,mpegversion=4,stream-format=adts ! queue ! {audio_pad}")
        self.pipe = Gst.parse_launch(desc)
        self.encoder = self.pipe.get_by_name("enc")
        self.encoder.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._frame)

    def _frame(self, pad, info):
        self.frames += 1
        return self.Gst.PadProbeReturn.OK

    def request_key_frame(self):
        self.encoder.send_event(self.GstVideo.video_event_new_upstream_force_key_unit(
            self.Gst.CLOCK_TIME_NONE, True, 0))

    def check(self):
        kind = self.Gst.MessageType
        msg = self.pipe.get_bus().pop_filtered(kind.ERROR | kind.EOS)
        if msg:
            raise RuntimeError(msg.parse_error()[0].message if msg.type == kind.ERROR
                               else "Screen capture ended")

    def __enter__(self):
        if self.pipe.set_state(self.Gst.State.PLAYING) == self.Gst.StateChangeReturn.FAILURE:
            self.pipe.set_state(self.Gst.State.NULL)
            raise RuntimeError("Could not start the GStreamer casting pipeline")
        return self

    def __exit__(self, *exc):
        self.pipe.set_state(self.Gst.State.NULL)
